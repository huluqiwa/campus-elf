"""快路径 Loop（M4-AI01b 步 4）：显式状态机 + SSE 事件产出 + 兜底链。

六段管道（design §6.2）：输入轻检（契约已限长）→ ROUTE（规则直通单意图，
卡 5-A）→ RETRIEVE（kb.search 工具 + 证据文本回查）→ GENERATE（LLM 流式）→
VERIFY（引用序号一致性——超范围引用**告警不改写**：delta 已发不可撤回，全量
输出护栏归 AI-09）→ 输出轻检（占位，AI-09）→ DONE。

事件契约（design §5.8）：meta → step(route/retrieve) → tool_call → tool_result
→ reasoning_summary → delta* → citation* → done；error 语义（retryable/partial）
见各分支。

预算（简报 D5，审查 M3 后修正表述）：`TURN_TIMEOUT` 硬超时只包 **LLM 建流+首
事件**；RETRIEVE 段由工具级 5s 超时（kb.search）+ 证据回查 `wait_for(5s)` 覆盖
——三层各管一段；delta 开始后流式按客户端节奏消费；LlmPort 自带连接/首 token
超时与熔断（AI-01a）。

trace：每个已开始回合必发（空壳先例延续）；审计 `flush` 在正常/失败路径收尾前
调用（客户端断开路径不 flush——取消上下文内写库需 shield，TD-018 口径）。
"""

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

from app.core.metrics import record_guard_hit
from app.harness.audit import AuditSink
from app.harness.capabilities import (
    CapabilityKind,
    CapabilityPlan,
    finds_fabricated_execution,
)
from app.harness.chat_tools import KB_SEARCH, TurnToolState, build_turn_tools
from app.harness.contracts import (
    AgentEvent,
    AgentEventType,
    GuardResult,
    StopReason,
    TenantContext,
    ToolCall,
    TraceRecord,
    TraceSpan,
)
from app.harness.guards.stream_guard import StreamSentinel
from app.harness.llm import LlmError, LlmMessage, LlmPort, LlmRequest, LlmStreamEvent
from app.harness.prompts import PromptRegistry
from app.harness.ref_semantics import REF_CONSISTENCY_RULE as _RULE_REF_CONSISTENCY
from app.harness.ref_semantics import REF_IRRELEVANT_RULE as _RULE_REF_IRRELEVANT
from app.harness.ref_semantics import (
    RefSemanticChecker,
    RefVerdict,
    parse_cited,
    parse_reference_occurrences,
    select_reference_citations,
    unbound_citation_indices,
)
from app.harness.refusal_scripts import NO_EVIDENCE_REFUSAL_TEXT
from app.harness.tools import ToolExecutor
from app.harness.trace import TraceRecorder, TraceSink
from app.kb.chat_retrieval import ChatEvidence, ChatRetriever

logger = logging.getLogger(__name__)

PROMPT_NAME = "kb_qa"
PROMPT_VERSION = "v3"

# 兜底话术（固定文案；不提示「存在但无权」——design §5.8）
# 普通拒答与「未上线能力兜底」解耦（TD-368）：无证据拒答 + 官方确认渠道见
# app/harness/refusal_scripts.py，能力文案仍由 capabilities.py 提供。
RETRIEVAL_FAILED_TEXT = "知识库检索暂时不可用，请稍后重试。"
LLM_UNCONFIGURED_TEXT = "AI 回答能力尚未配置，请联系管理员。"

_REF_PATTERN = re.compile(r"\[(\d+)\]")


def format_evidence(evidence: list[ChatEvidence]) -> str:
    """证据块拼装：[n]（文档 · 章节 · 页码）+ 文本（页码缺省省略）。

    快路径与 ReAct 共用（引用编号全局一致）。
    """

    blocks: list[str] = []
    for index, item in enumerate(evidence, start=1):
        source = item.doc_title or "未命名文档"
        if item.section_path:
            source += f" · {item.section_path}"
        if item.page_start:
            source += f" · 第{item.page_start}页"
        blocks.append(f"[{index}]（{source}）\n{item.text}")
    return "\n\n".join(blocks)


class FastPathLoop:
    """快路径编排器（use-site 构造；端口注入对齐 AI-01a 纪律）。

    参数:
        llm_port: LLM 端口；None = 未配置（对话走 LLM_NOT_CONFIGURED 兜底）。
        retriever: chat 检索器（kb.search 工具面 + 证据文本回查）。
        prompt_registry: 生产 Prompt 注册表（Git 版本化模板）。
        trace_sink: 本地 trace sink（InMemory；落库随会话持久化点）。
        audit_sink: 审计端口（DbAuditSink——append 缓冲 + flush 落库）。
        turn_timeout_s: 首 token 前关键段硬超时（秒）。
    """

    def __init__(
        self,
        *,
        llm_port: LlmPort | None,
        retriever: ChatRetriever,
        prompt_registry: PromptRegistry,
        trace_sink: TraceSink,
        audit_sink: AuditSink,
        guard_events_sink: Any | None = None,
        ref_checker: RefSemanticChecker | None = None,
        turn_timeout_s: float = 30.0,
        retrieve_timeout_s: float = 5.0,
    ) -> None:
        self._llm_port = llm_port
        self._retriever = retriever
        self._prompt_registry = prompt_registry
        self._trace_sink = trace_sink
        self._audit_sink = audit_sink
        self._guard_events_sink = guard_events_sink
        self._ref_checker = ref_checker
        self._turn_timeout_s = turn_timeout_s
        self._retrieve_timeout_s = retrieve_timeout_s

    async def run(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        turn_id: UUID,
        message: str,
        conversation_id: UUID | None = None,
        permissions: frozenset[str] | None = None,
        skip_route_stage: bool = False,
        trace_id: str | None = None,
        history: list[dict[str, str]] | None = None,
        capability: CapabilityPlan | None = None,
        success_stop_reason: StopReason | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """执行一个快路径回合；产出 SSE 事件（类型化 AgentEvent）。

        参数:
            permissions: principal 实际权限集（TD-334——ctx 从实际权限派生）；
                None 仅限测试/兼容，生产路径由 orchestrator 必传。
            skip_route_stage: True = orchestrator 已发 meta/step(route)（本 loop 跳过——D1）。
            trace_id: orchestrator 传入的回合 trace id（None 时自行生成）。
        """

        trace_id_resolved = trace_id if trace_id is not None else uuid4().hex
        conversation = conversation_id if conversation_id is not None else uuid4()
        started = time.perf_counter()
        recorder = TraceRecorder(self._trace_sink)
        state = TurnToolState()
        registry = build_turn_tools(retriever=self._retriever, state=state)
        executor = ToolExecutor(registry, trace=recorder, audit=self._audit_sink)
        # 工具权限（TD-334）：从 principal 实际权限派生（orchestrator 必传）；
        # None 仅测试/兼容路径沿用同码集。data_scope 均 "none"，无需范围集。
        ctx = TenantContext(
            tenant_id=tenant_id,
            user_id=user_id,
            permissions=permissions
            if permissions is not None
            else frozenset({"campus.chat.use", "campus.nav"}),
        )
        evidence: list[ChatEvidence] = []
        yielded_any_delta = False
        first_token_ms: int | None = None
        final_stop_reason = success_stop_reason or StopReason.FINAL_ANSWER
        fallback_stop_reason = success_stop_reason or StopReason.CAPABILITY_FALLBACK

        def elapsed_ms() -> int:
            return int((time.perf_counter() - started) * 1000)

        spans: list[TraceSpan] = []
        trace_intents = [capability.id] if capability is not None else ["kb_qa"]

        def finish_trace(
            *, stop_reason: StopReason | None, error_code: str | None, tokens_in: int, tokens_out: int
        ) -> None:
            """回合收尾 trace（正常/失败/取消路径共用；空壳先例「必发」）。

            段 span 随 record 内嵌（对齐空壳先例形状）；工具 span 由 ToolExecutor
            经 recorder 独立写入。
            """

            recorder.record_turn(
                TraceRecord(
                    trace_id=trace_id_resolved,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    conversation_id=conversation,
                    turn_id=turn_id,
                    intents=trace_intents,
                    route_path="fast",
                    provider=self._llm_port.provider_name if self._llm_port else "",
                    model=self._llm_port.model_name if self._llm_port else "",
                    prompt_name=PROMPT_NAME,
                    prompt_version=PROMPT_VERSION,
                    prompt_hash=self._prompt_hash(),
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    first_token_ms=first_token_ms or 0,
                    latency_ms=elapsed_ms(),
                    stop_reason=stop_reason,
                    error_code=error_code,
                    spans=list(spans),
                )
            )

        def event(kind: AgentEventType, payload: dict[str, object]) -> AgentEvent:
            return AgentEvent(type=kind, payload=payload)

        def record_guard(direction: str, results: list[GuardResult]) -> None:
            """护栏命中：metrics + guard_events 缓冲（A5）。"""

            for result in results:
                record_guard_hit(result.rule, result.severity, direction)
            if self._guard_events_sink is not None and results:
                self._guard_events_sink.append(
                    tenant_id=tenant_id,
                    trace_id=trace_id_resolved,
                    direction=direction,
                    results=results,
                )

        async def flush_guards() -> None:
            flush = getattr(self._guard_events_sink, "flush", None)
            if flush is not None:
                await flush()

        def stream_stage_span(name: str, started_at_ms: int, ok: bool) -> None:
            span = TraceSpan(
                trace_id=trace_id_resolved,
                tenant_id=tenant_id,
                span_type=name,
                name=name,
                start_ms=started_at_ms,
                duration_ms=elapsed_ms() - started_at_ms,
                status="ok" if ok else "error",
            )
            spans.append(span)
            recorder.record_span(span)

        try:
            if not skip_route_stage:
                yield event(
                    AgentEventType.META,
                    {
                        "turn_id": str(turn_id),
                        "trace_id": trace_id_resolved,
                        "conversation_id": str(conversation),
                    },
                )
                yield event(
                    AgentEventType.STEP, {"stage": "route", "label": "正在理解问题"}
                )
            if capability is not None and capability.kind is CapabilityKind.UNSUPPORTED:
                # 未上线能力（TD-366）：检索前短路——不发 kb.search、不调 LLM，
                # 直接给版本化兜底话术，stop_reason=CAPABILITY_FALLBACK。
                yield event(
                    AgentEventType.REASONING_SUMMARY,
                    {"summary": "该功能当前版本暂不支持"},
                )
                first_token_ms = elapsed_ms()
                yield event(AgentEventType.DELTA, {"text": capability.fallback_text})
                yield event(
                    AgentEventType.DONE,
                    {
                        "turn_id": str(turn_id),
                        "trace_id": trace_id_resolved,
                        "tokens_in": 0,
                        "tokens_out": 0,
                        "first_token_ms": first_token_ms,
                        "latency_ms": elapsed_ms(),
                        "stop_reason": StopReason.CAPABILITY_FALLBACK.value,
                    },
                )
                await self._flush_audit()
                await flush_guards()
                finish_trace(
                    stop_reason=StopReason.CAPABILITY_FALLBACK,
                    error_code=None,
                    tokens_in=0,
                    tokens_out=0,
                )
                return
            retrieve_started = elapsed_ms()
            yield event(
                AgentEventType.STEP,
                {"stage": "retrieve", "label": "正在检索学校知识库"},
            )
            yield event(
                AgentEventType.TOOL_CALL, {"tool": KB_SEARCH, "status": "running"}
            )
            result = await executor.execute(
                ToolCall(tool=KB_SEARCH, args={"query": message}, trace_id=trace_id_resolved), ctx
            )
            if not result.ok or not isinstance(result.data, dict):
                yield event(
                    AgentEventType.TOOL_RESULT,
                    {
                        "tool": KB_SEARCH,
                        "status": "error",
                        "duration_ms": result.duration_ms,
                    },
                )
                yield event(
                    AgentEventType.ERROR,
                    {
                        "code": "RETRIEVAL_FAILED",
                        "message": RETRIEVAL_FAILED_TEXT,
                        "retryable": True,
                        "partial": False,
                    },
                )
                stream_stage_span("retrieve", retrieve_started, ok=False)
                await self._flush_audit()
                await flush_guards()
                finish_trace(stop_reason=None, error_code="RETRIEVAL_FAILED", tokens_in=0, tokens_out=0)
                return
            hits = result.data.get("hits", [])
            yield event(
                AgentEventType.TOOL_RESULT,
                {
                    "tool": KB_SEARCH,
                    "status": "ok",
                    "duration_ms": result.duration_ms,
                    "hits": len(hits),
                },
            )
            try:
                evidence = list(
                    await asyncio.wait_for(
                        self._retriever.load_texts(tenant_id, hits),
                        timeout=self._retrieve_timeout_s,
                    )
                )
            except TimeoutError:
                yield event(
                    AgentEventType.ERROR,
                    {
                        "code": "RETRIEVAL_FAILED",
                        "message": RETRIEVAL_FAILED_TEXT,
                        "retryable": True,
                        "partial": False,
                    },
                )
                stream_stage_span("retrieve", retrieve_started, ok=False)
                await self._flush_audit()
                await flush_guards()
                finish_trace(
                    stop_reason=None, error_code="RETRIEVAL_FAILED", tokens_in=0, tokens_out=0
                )
                return
            state.set_evidence(evidence)
            if not evidence:
                # 零命中（含人群空集 fail-closed）：兜底话术，不提示「存在但无权」
                stream_stage_span("retrieve", retrieve_started, ok=True)
                if (
                    capability is not None
                    and capability.kind is CapabilityKind.WRITE_OPERATION
                ):
                    fallback_text = capability.fallback_text
                    fallback_summary = "没有找到相关流程资料，提供替代办理路径"
                else:
                    fallback_text = NO_EVIDENCE_REFUSAL_TEXT
                    fallback_summary = "没有找到相关资料"
                yield event(
                    AgentEventType.REASONING_SUMMARY,
                    {"summary": fallback_summary},
                )
                yield event(AgentEventType.DELTA, {"text": fallback_text})
                yield event(
                    AgentEventType.DONE,
                    {
                        "turn_id": str(turn_id),
                        "trace_id": trace_id_resolved,
                        "tokens_in": 0,
                        "tokens_out": 0,
                        "first_token_ms": elapsed_ms(),
                        "latency_ms": elapsed_ms(),
                        "stop_reason": fallback_stop_reason.value,
                    },
                )
                await self._flush_audit()
                await flush_guards()
                finish_trace(
                    stop_reason=fallback_stop_reason, error_code=None,
                    tokens_in=0, tokens_out=0,
                )
                return
            yield event(
                AgentEventType.REASONING_SUMMARY,
                {"summary": f"已找到 {len(evidence)} 条相关资料，正在核对引用"},
            )
            if self._llm_port is None:
                yield event(
                    AgentEventType.ERROR,
                    {
                        "code": "LLM_NOT_CONFIGURED",
                        "message": LLM_UNCONFIGURED_TEXT,
                        "retryable": False,
                        "partial": False,
                    },
                )
                await self._flush_audit()
                await flush_guards()
                finish_trace(
                    stop_reason=StopReason.CAPABILITY_FALLBACK,
                    error_code="LLM_NOT_CONFIGURED",
                    tokens_in=0,
                    tokens_out=0,
                )
                return

            generate_started = elapsed_ms()
            # TD-368：规则走可信 system 消息，证据/问题走不可信 user 数据。
            system_rules, prompt = self._prompt_registry.render_parts(
                PROMPT_NAME,
                PROMPT_VERSION,
                question=message,
                evidence=self._format_evidence(evidence),
            )
            # AI-06：上下文注入——近 10 轮对话原文 + 当前问题（含证据）
            llm_messages: list[LlmMessage] = []
            if system_rules:
                llm_messages.append(LlmMessage(role="system", content=system_rules))
            if (
                capability is not None
                and capability.kind is CapabilityKind.WRITE_OPERATION
                and capability.readonly_directive
            ):
                # 写操作（TD-366）：只读约束作为额外 system 约束，禁止声称已代办
                llm_messages.append(
                    LlmMessage(role="system", content=capability.readonly_directive)
                )
            for m in (history or []):
                llm_messages.append(LlmMessage(role=m["role"], content=m["content"]))
            llm_messages.append(LlmMessage(role="user", content=prompt))
            request = LlmRequest(messages=llm_messages)
            stream = self._llm_port.stream(request)
            tokens_in: int | None = None
            tokens_out: int | None = None
            write_operation = (
                capability is not None
                and capability.kind is CapabilityKind.WRITE_OPERATION
            )

            def _write_claim_block(text: str) -> GuardResult | None:
                if finds_fabricated_execution(text):
                    return GuardResult(
                        action="block",
                        rule="output.write_claim",
                        severity="high",
                        reason="fabricated_execution_claim",
                        replacement=capability.fallback_text if capability else "",
                    )
                return None

            sentinel = StreamSentinel(
                evidence_count=len(evidence),
                hold_until_final=write_operation,
                extra_block=_write_claim_block if write_operation else None,
            )
            guard_terminated = False
            # AI-04：答案全文累计（= 用户实际所见：正常分片 + 哨兵替换文本 + 尾片）
            answer_parts: list[str] = []
            try:
                # 首 token 前 30s 硬超时（D5：关键段；delta 后流式按客户端节奏）。
                async with asyncio.timeout(self._turn_timeout_s):
                    first: LlmStreamEvent = await stream.__anext__()
                # first_token_ms 口径=回合起点（含 route/retrieve——m2 审查修正：
                # P95 门禁按完整回合计，两路径口径统一）
                first_token_ms = elapsed_ms()
                async for llm_event in self._stream_with_first(first, stream):
                    if llm_event.kind == "delta":
                        if not yielded_any_delta:
                            first_token_ms = elapsed_ms()
                        chunk = sentinel.feed(llm_event.text_delta or "")
                        if chunk.results:
                            record_guard("output", chunk.results)
                        if chunk.terminated:
                            guard_terminated = True
                            answer_parts.append(chunk.replacement_text or "")
                            yield event(
                                AgentEventType.DELTA,
                                {"text": chunk.replacement_text or ""},
                            )
                            break
                        if chunk.text:
                            yielded_any_delta = True
                            answer_parts.append(chunk.text)
                            yield event(
                                AgentEventType.DELTA, {"text": chunk.text}
                            )
                    elif llm_event.kind == "finish":
                        stream_stage_span("generate", generate_started, ok=True)
                    elif llm_event.kind == "usage":
                        tokens_in = llm_event.tokens_in
                        tokens_out = llm_event.tokens_out
            except LlmError as exc:
                yield event(
                    AgentEventType.ERROR,
                    {
                        "code": exc.code.value,
                        "message": self._llm_safe_text(exc.code.value),
                        "retryable": exc.retryable,
                        "partial": yielded_any_delta,
                    },
                )
                stream_stage_span("generate", generate_started, ok=False)
                await self._flush_audit()
                await flush_guards()
                finish_trace(
                    stop_reason=None, error_code=exc.code.value, tokens_in=tokens_in or 0,
                    tokens_out=tokens_out or 0,
                )
                return
            except TimeoutError:
                yield event(
                    AgentEventType.ERROR,
                    {
                        "code": "LLM_TIMEOUT",
                        "message": self._llm_safe_text("LLM_TIMEOUT"),
                        "retryable": True,
                        "partial": yielded_any_delta,
                    },
                )
                stream_stage_span("generate", generate_started, ok=False)
                await self._flush_audit()
                await flush_guards()
                finish_trace(
                    stop_reason=StopReason.TIMEOUT, error_code="LLM_TIMEOUT",
                    tokens_in=tokens_in or 0, tokens_out=tokens_out or 0,
                )
                return

            tail = sentinel.flush_final()
            if tail.results:
                record_guard("output", tail.results)
            if tail.terminated:
                # M2：尾片 blocking 命中（flush_final 终止）——与 feed 期 guard_terminated 同款处置
                answer_parts.append(tail.replacement_text or "")
                yield event(
                    AgentEventType.DELTA,
                    {"text": tail.replacement_text or ""},
                )
            if guard_terminated:
                yield event(
                    AgentEventType.DONE,
                    {
                        "turn_id": str(turn_id),
                        "trace_id": trace_id_resolved,
                        # guard 终止：tokens 按已消费计（usage 可能未到——口径固定为 0 或已报数）
                        "tokens_in": tokens_in if tokens_in is not None else 0,
                        "tokens_out": tokens_out if tokens_out is not None else 0,
                        "first_token_ms": first_token_ms or 0,
                        "latency_ms": elapsed_ms(),
                        "stop_reason": StopReason.GUARD_BLOCK.value,
                    },
                )
                await self._flush_audit()
                await flush_guards()
                finish_trace(
                    stop_reason=StopReason.GUARD_BLOCK, error_code=None,
                    tokens_in=tokens_in or 0, tokens_out=tokens_out or 0,
                )
                return
            if tail.text:
                yielded_any_delta = True
                answer_parts.append(tail.text)
                yield event(AgentEventType.DELTA, {"text": tail.text})

            # AI-04：citation 被引子集 + 语义过滤（时序：全文已生成完毕）
            answer_text = "".join(answer_parts)
            kept_indices, removed_verdicts = await self._resolve_citations(
                answer_text, evidence
            )
            # TD-446：正文标记必须与最终 citation.index 一致；delta 已发不可撤回，
            # 这里只写只读 guard/span 供评分与观测，不改用户所见正文。两个事件基于
            # 同一次最终集合：先记录集合一致性，再记录随后输出的语义剔除原因。
            unbound_indices = unbound_citation_indices(
                answer_text, len(evidence), kept_indices
            )
            if unbound_indices:
                record_guard(
                    "output",
                    [
                        GuardResult(
                            action="allow",
                            rule=_RULE_REF_CONSISTENCY,
                            severity="low",
                            reason=(
                                "正文引用序号未在 citation 事件保留："
                                + ",".join(str(i) for i in unbound_indices)
                            ),
                        )
                    ],
                )
                spans.append(
                    TraceSpan(
                        trace_id=trace_id_resolved,
                        tenant_id=tenant_id,
                        span_type="verify",
                        name="ref_consistency",
                        start_ms=elapsed_ms(),
                        duration_ms=0,
                        attributes={
                            "unbound_count": len(unbound_indices),
                            "unbound_indices": ",".join(
                                str(i) for i in unbound_indices
                            ),
                        },
                    )
                )
                recorder.record_span(spans[-1])
            if removed_verdicts:
                non_nav_occurrence_count = sum(
                    1
                    for item in parse_reference_occurrences(
                        answer_text, len(evidence),
                    )
                    if not evidence[item.index - 1].chunk_id.startswith("nav:")
                )
                removed_context_modes = tuple(
                    dict.fromkeys(
                        mode
                        for verdict in removed_verdicts
                        for mode in verdict.context_modes
                    )
                )
                irrelevant_positions = tuple(
                    occurrence.position
                    for verdict in removed_verdicts
                    for occurrence in verdict.occurrences
                    if not occurrence.relevant
                )
                spans.append(
                    TraceSpan(
                        trace_id=trace_id_resolved,
                        tenant_id=tenant_id,
                        span_type="verify",
                        name="ref_semantics",
                        start_ms=elapsed_ms(),
                        duration_ms=0,
                        attributes={
                            "checked": len(kept_indices) + len(removed_verdicts),
                            "removed": len(removed_verdicts),
                            "min_similarity": (
                                self._ref_checker.min_similarity
                                if self._ref_checker is not None
                                else None
                            ),
                            "non_nav_occurrence_count": non_nav_occurrence_count,
                            "removed_indices": ",".join(
                                str(verdict.index) for verdict in removed_verdicts
                            ),
                            "removed_context_modes": ",".join(removed_context_modes),
                            "irrelevant_occurrence_positions": ",".join(
                                str(position) for position in irrelevant_positions
                            ),
                        },
                    )
                )
                recorder.record_span(spans[-1])  # 与 stage_span 同款双通道（第 1 轮审查 Minor-5）
                guard_results = [
                    GuardResult(
                        action="redact",
                        rule=_RULE_REF_IRRELEVANT,
                        severity="low",
                        reason=(
                            f"引用 [{verdict.index}] 的局部上下文与证据语义"
                            f"相关性不足（sim={verdict.similarity:.2f}）——citation 剔除"
                        ),
                    )
                    for verdict in removed_verdicts
                ]
                record_guard("output", guard_results)
            for index in kept_indices:
                item = evidence[index - 1]
                yield event(
                    AgentEventType.CITATION,
                    {
                        "index": index,
                        "chunk_id": item.chunk_id,
                        "document": item.doc_title,
                        "page": item.page_start,
                        "section": item.section_path,
                    },
                )
            yield event(
                AgentEventType.DONE,
                {
                    "turn_id": str(turn_id),
                    "trace_id": trace_id_resolved,
                    # usage 未报时计 0（不伪造 provider 报数；A7 红线同源纪律）
                    "tokens_in": tokens_in if tokens_in is not None else 0,
                    "tokens_out": tokens_out if tokens_out is not None else 0,
                    "first_token_ms": first_token_ms or 0,
                    "latency_ms": elapsed_ms(),
                    "stop_reason": final_stop_reason.value,
                },
            )
            await self._flush_audit()
            await flush_guards()
            finish_trace(
                stop_reason=final_stop_reason, error_code=None,
                tokens_in=tokens_in or 0, tokens_out=tokens_out or 0,
            )
        except (GeneratorExit, asyncio.CancelledError):
            # 客户端断开/任务取消：trace 必发（USER_CANCELLED）；取消上下文内不 flush
            # 审计（写库需 shield——TD-018 口径）。
            finish_trace(
                stop_reason=StopReason.USER_CANCELLED, error_code=None,
                tokens_in=0, tokens_out=0,
            )
            raise
        except Exception:
            logger.exception("chat 快路径回合内部错误")
            yield event(
                AgentEventType.ERROR,
                {
                    "code": "STREAM_ERROR",
                    "message": "回答生成失败，请重试",
                    "retryable": True,
                    "partial": yielded_any_delta,
                },
            )
            await self._flush_audit()
            await flush_guards()
            finish_trace(stop_reason=None, error_code="STREAM_ERROR", tokens_in=0, tokens_out=0)

    async def _stream_with_first(
        self, first: LlmStreamEvent, stream: AsyncIterator[LlmStreamEvent]
    ) -> AsyncIterator[LlmStreamEvent]:
        """先产出超时段内取到的首事件，再继续余下流。"""

        yield first
        async for llm_event in stream:
            yield llm_event

    async def _resolve_citations(
        self, answer_text: str, evidence: list[ChatEvidence],
    ) -> tuple[list[int], list[RefVerdict]]:
        """citation 被引子集 + 语义过滤（AI-04）：返回（保留序号升序, 剔除明细）。

        checker=None → 仅正文解析（D1）；checker 故障 → fail-open 按正文解析
        并 warning（A4——质量检查不阻塞回合）。剔除事件的落库/计数由调用方
        在拿到 removed 后执行。
        """

        cited = parse_cited(answer_text, len(evidence))
        if self._ref_checker is None:
            return cited, []
        try:
            result = await self._ref_checker.check(answer_text, evidence)
            return select_reference_citations(answer_text, len(evidence), result)
        except Exception:
            logger.warning(
                "引用语义校验失败（fail-open：按正文解析保留被引 citation）",
                exc_info=True,
            )
            return cited, []

    def _prompt_hash(self) -> str:
        """当前生产 prompt 的 sha256（trace 元数据）。"""

        spec = self._prompt_registry.get(PROMPT_NAME, PROMPT_VERSION)
        return spec.sha256

    def _format_evidence(self, evidence: list[ChatEvidence]) -> str:
        """证据块拼装：[n]（文档 · 章节 · 页码）+ 文本（页码缺省省略）。"""

        blocks: list[str] = []
        for index, item in enumerate(evidence, start=1):
            source = item.doc_title or "未命名文档"
            if item.section_path:
                source += f" · {item.section_path}"
            if item.page_start:
                source += f" · 第{item.page_start}页"
            blocks.append(f"[{index}]（{source}）\n{item.text}")
        return "\n\n".join(blocks)

    def _llm_safe_text(self, code: str) -> str:
        """error 事件话术（固定安全文案映射；不透传 provider 细节）。"""

        return {
            "LLM_TIMEOUT": "回答生成超时，请重试",
            "LLM_BREAKER_OPEN": "AI 服务暂时不可用，请稍后重试",
            "LLM_RATE_LIMITED": "提问过于频繁，请稍后重试",
            "LLM_AUTH": "AI 服务鉴权失败，请联系管理员",
            "LLM_NOT_CONFIGURED": "AI 回答能力尚未配置，请联系管理员",
        }.get(code, "回答生成失败，请重试")

    async def _flush_audit(self) -> None:
        """回合收尾审计落库（DbAuditSink.flush；失败已在 sink 内记 warning）。"""

        flush = getattr(self._audit_sink, "flush", None)
        if flush is not None:
            await flush()
