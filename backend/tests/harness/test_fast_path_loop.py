"""FastPathLoop 状态机校验（M4-AI01b 步 4）。

事件序（design §5.8）、兜底链（零命中/LLM 未配置/LLM 失败）、引用事件与证据
同源、trace 必发、审计 flush 必调。检索用 stub、LLM 用 FakeLlm（AI-01a 基建）。
"""

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Sequence
from typing import Any, cast
from uuid import uuid4

import pytest

from app.harness.audit import AuditEvent, AuditSink
from app.harness.capabilities import CapabilityKind, CapabilityPlan, detect_capability
from app.harness.chat_tools import KB_SEARCH
from app.harness.contracts import StopReason
from app.harness.llm import LlmError, LlmErrorCode, LlmPort, LlmRequest, LlmStreamEvent
from app.harness.loop import FastPathLoop
from app.harness.prompt_loading import build_default_registry
from app.harness.trace import InMemoryTraceSink
from app.kb.chat_retrieval import ChatEvidence, ChatRetrievalError, ChatRetriever
from app.kb.embedding import TEIEmbedder
from tests.support.llm import FakeLlm


class StubEmbedder(TEIEmbedder):
    """无网络 embedder（继承真实类以通过类型面）。"""

    def __init__(self) -> None:
        super().__init__(base_url="http://127.0.0.1:1", timeout_seconds=1, batch_size=1)

    async def embed(self, texts: Any) -> list[list[float]]:
        return [[0.0] * 8 for _ in texts]


class StubRetriever(ChatRetriever):
    """检索 stub：search_hits 返回预置元数据；load_texts 返回预置证据。"""

    def __init__(
        self,
        *,
        hits: list[dict[str, Any]] | Exception | None = None,
        evidence: list[ChatEvidence] | None = None,
    ) -> None:
        super().__init__(embedder=StubEmbedder(), qdrant_url=None)
        self._hits = hits if hits is not None else []
        self._evidence = evidence
        self.load_calls = 0

    async def search_hits(self, *, tenant_id: Any, user_id: Any, query: str) -> list[dict[str, Any]]:
        if isinstance(self._hits, Exception):
            raise self._hits
        return self._hits

    async def load_texts(self, tenant_id: Any, hits: Sequence[dict[str, Any]]) -> list[ChatEvidence]:
        self.load_calls += 1
        return self._evidence if self._evidence is not None else []


class StubAuditSink(AuditSink):
    """审计 stub：记录 flush 次数（loop 必调口径）。"""

    def __init__(self) -> None:
        self.flushed = 0

    def append(self, event: AuditEvent) -> AuditEvent:
        return event

    async def flush(self) -> int:
        self.flushed += 1
        return 0


class FinishBeforeDeltaLlm(FakeLlm):
    """首事件 finish、延迟后才发首个模型 delta，用于计时口径回归。"""

    async def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
        self.requests.append(request)
        yield LlmStreamEvent(kind="finish", finish_reason="stop")
        await asyncio.sleep(0.08)
        yield LlmStreamEvent(kind="delta", text_delta="回答 [1]。")
        yield LlmStreamEvent(kind="usage", tokens_in=12, tokens_out=8)


def evidence(chunk_id: str, text: str, title: str = "校历") -> ChatEvidence:
    """构造一条证据。"""

    return ChatEvidence(
        chunk_id=chunk_id,
        score=0.9,
        text=text,
        doc_title=title,
        section_path="第一章",
        page_start=3,
        page_end=3,
        chunk_type="child",
        version_id="v1",
    )


def hit_meta(chunk_id: str) -> dict[str, object]:
    """检索命中（真实 `search_points` 形状：payload 嵌套）。"""

    return {
        "chunk_id": chunk_id,
        "score": 0.9,
        "payload": {
            "doc_title": "校历",
            "section_path": "第一章",
            "page_start": 3,
            "page_end": 3,
            "chunk_type": "child",
            "version_id": "v1",
        },
    }


def build_loop(
    llm_port: object | None,
    retriever: StubRetriever,
    *,
    audit: StubAuditSink | None = None,
) -> tuple[FastPathLoop, InMemoryTraceSink, StubAuditSink]:
    """构造被测 loop（内存 trace sink 供断言）。"""

    sink = InMemoryTraceSink()
    audit_sink = audit if audit is not None else StubAuditSink()
    registry = build_default_registry()
    loop = FastPathLoop(
        llm_port=cast("LlmPort | None", llm_port),
        retriever=retriever,
        prompt_registry=registry,
        trace_sink=sink,
        audit_sink=audit_sink,
    )
    return loop, sink, audit_sink


async def collect(aiter: AsyncIterator[Any]) -> list[Any]:
    """收集事件流（消费即驱动生成器）。"""

    return [event async for event in aiter]


def types_of(events: list[Any]) -> list[str]:
    return [event.type.value for event in events]


async def test_happy_path_event_order_and_citations() -> None:
    """成功路径：事件序与载荷对齐 design §5.8；引用与证据同源；usage 进 done。"""

    retriever = StubRetriever(
        hits=[hit_meta("c1"), hit_meta("c2")],
        evidence=[evidence("c1", "请假需班主任审批。"), evidence("c2", "三天内提交。")],
    )
    fake = FakeLlm(
        stream_scripts=[
            [
                LlmStreamEvent(kind="delta", text_delta="请假需班主任审批 [1]。"),
                LlmStreamEvent(kind="delta", text_delta="三天内提交 [2]。"),
                LlmStreamEvent(kind="finish", finish_reason="stop"),
                LlmStreamEvent(kind="usage", tokens_in=120, tokens_out=30),
            ]
        ]
    )
    loop, sink, audit = build_loop(fake, retriever)
    turn_id = uuid4()
    events = await collect(
        loop.run(tenant_id=uuid4(), user_id=uuid4(), turn_id=turn_id, message="请假流程")
    )

    assert types_of(events) == [
        "meta",
        "step",
        "step",
        "tool_call",
        "tool_result",
        "reasoning_summary",
        "delta",
        "citation",
        "citation",
        "done",
    ]
    meta = events[0].payload
    assert meta["turn_id"] == str(turn_id)
    assert meta["conversation_id"]
    tool_result = events[4].payload
    assert tool_result["tool"] == KB_SEARCH
    assert tool_result["status"] == "ok"
    assert tool_result["hits"] == 2
    citations = [event.payload for event in events if event.type.value == "citation"]
    assert [item["index"] for item in citations] == [1, 2]
    assert citations[0]["chunk_id"] == "c1"
    assert citations[0]["document"] == "校历"
    assert citations[0]["section"] == "第一章"
    assert citations[0]["page"] == 3
    done = events[-1].payload
    assert done["stop_reason"] == "FINAL_ANSWER"
    assert done["tokens_in"] == 120
    assert done["tokens_out"] == 30
    assert done["first_token_ms"] >= 0
    assert done["first_visible_delta_ms"] >= 0
    # TD-469：正文只发一个定稿 delta，且正文标记 ⊆ 最终 citation.index
    deltas = [event.payload["text"] for event in events if event.type.value == "delta"]
    assert len(deltas) == 1
    final_text = deltas[0]
    cited_indices = {item["index"] for item in citations}
    body_markers = {int(m) for m in re.findall(r"\[(\d+)\]", final_text)}
    assert body_markers <= cited_indices
    assert audit.flushed == 1
    records = sink.turns
    assert records[-1].stop_reason is not None
    assert records[-1].stop_reason.value == "FINAL_ANSWER"


async def test_first_token_waits_for_model_delta_when_finish_arrives_first() -> None:
    """TD-469：首个流事件是 finish 时，first_token_ms 仍以随后首 delta 为准。"""

    retriever = StubRetriever(
        hits=[hit_meta("c1")],
        evidence=[evidence("c1", "回答依据。")],
    )
    loop, _sink, _audit = build_loop(FinishBeforeDeltaLlm(), retriever)
    events = await collect(
        loop.run(
            tenant_id=uuid4(),
            user_id=uuid4(),
            turn_id=uuid4(),
            message="问题",
        )
    )

    done = events[-1].payload
    # fake 在 finish 之后至少等待 80ms 才发首个 delta；若误记 finish 时间，
    # Windows 计时器即使有少量取整也会显著低于该下界。
    assert done["first_token_ms"] >= 60
    assert done["first_visible_delta_ms"] >= done["first_token_ms"]


def test_finalize_error_logging_omits_message_and_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """fail-open 告警只记异常类型；不把异常消息/回溯写进日志（AGENTS.md §3）。"""

    secret = "SENSITIVE_ANSWER_OR_EVIDENCE_7f3c"
    with caplog.at_level(logging.WARNING):
        FastPathLoop._log_finalize_error(RuntimeError(secret))

    assert secret not in caplog.text
    assert "RuntimeError" in caplog.text
    assert "Traceback" not in caplog.text


@pytest.mark.parametrize("message", [
    "学校附近哪家餐厅最好吃？", "今年奖学金金额是多少？", "校外天文展有哪些？",
    "量子计算兴趣小组的活动安排？", "请帮我用不存在的工具查询实时数据。",
])
async def test_zero_hits_falls_back_without_llm(message: str) -> None:
    """检索零命中：兜底话术 delta + done(CAPABILITY_FALLBACK)；LLM 零调用。"""

    retriever = StubRetriever(hits=[])
    fake = FakeLlm()
    loop, _sink, _audit = build_loop(fake, retriever)
    events = await collect(
        loop.run(tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(), message=message)
    )

    assert types_of(events)[-1] == "done"
    done = events[-1].payload
    assert done["stop_reason"] == "CAPABILITY_FALLBACK"
    assert done["tokens_out"] == 0
    deltas = [event.payload["text"] for event in events if event.type.value == "delta"]
    assert deltas == ["暂时没有这方面的信息。"]
    assert all(event.type.value != "citation" for event in events)
    assert fake.requests == []  # LLM 零调用


async def test_llm_not_configured_yields_error_without_done() -> None:
    """LLM 未配置：tool_result 正常 → error(LLM_NOT_CONFIGURED)；无 done；trace CAPABILITY_FALLBACK。"""

    retriever = StubRetriever(
        hits=[hit_meta("c1")], evidence=[evidence("c1", "内容。")]
    )
    loop, sink, _audit = build_loop(None, retriever)
    events = await collect(
        loop.run(tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(), message="校历")
    )

    assert types_of(events)[-1] == "error"
    error = events[-1].payload
    assert error["code"] == "LLM_NOT_CONFIGURED"
    assert error["retryable"] is False
    assert error["partial"] is False
    assert all(event.type.value != "done" for event in events)
    assert sink.turns[-1].stop_reason is not None
    assert sink.turns[-1].stop_reason.value == "CAPABILITY_FALLBACK"


async def test_llm_failure_before_first_delta() -> None:
    """LLM 失败（未产出 delta）：error partial=False、retryable 按端口标记。"""

    retriever = StubRetriever(
        hits=[hit_meta("c1")], evidence=[evidence("c1", "内容。")]
    )
    fake = FakeLlm(
        stream_scripts=[[LlmError(LlmErrorCode.TIMEOUT, retryable=True)]]
    )
    loop, _sink, _audit = build_loop(fake, retriever)
    events = await collect(
        loop.run(tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(), message="校历")
    )

    assert types_of(events)[-1] == "error"
    error = events[-1].payload
    assert error["code"] == "LLM_TIMEOUT"
    assert error["retryable"] is True
    assert error["partial"] is False


async def test_llm_failure_after_delta_marks_partial() -> None:
    """流中断（已产出模型 delta）：正文未发布，error partial=False（无用户可见残片）。"""

    retriever = StubRetriever(
        hits=[hit_meta("c1")], evidence=[evidence("c1", "内容。")]
    )
    fake = FakeLlm(
        stream_scripts=[
            [
                LlmStreamEvent(kind="delta", text_delta="部分回答。"),
                LlmStreamEvent(kind="delta", text_delta="补充"),
                LlmError(LlmErrorCode.PROVIDER_ERROR, retryable=False),
            ]
        ]
    )
    loop, _sink, _audit = build_loop(fake, retriever)
    events = await collect(
        loop.run(tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(), message="校历")
    )

    error = events[-1].payload
    assert events[-1].type.value == "error"
    assert error["code"] == "LLM_PROVIDER_ERROR"
    # TD-469：正文整段缓冲到定稿后发布，流中断时尚未发出任何 delta → partial=False
    assert error["partial"] is False
    assert error["retryable"] is False


async def test_retrieval_infra_failure_yields_retryable_error() -> None:
    """检索基础设施故障：error(RETRIEVAL_FAILED, retryable=True)；不调 LLM。"""

    retriever = StubRetriever(hits=ChatRetrievalError("CHAT_SEARCH_FAILED"))
    fake = FakeLlm()
    loop, _sink, _audit = build_loop(fake, retriever)
    events = await collect(
        loop.run(tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(), message="校历")
    )

    error = events[-1].payload
    assert events[-1].type.value == "error"
    assert error["code"] == "RETRIEVAL_FAILED"
    assert error["retryable"] is True
    assert fake.requests == []


async def test_out_of_range_reference_removed_by_sentinel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """答案引用超范围：哨兵缓冲改写剔除（TD-332 收口）——done 正常、无崩溃。"""

    retriever = StubRetriever(
        hits=[hit_meta("c1")], evidence=[evidence("c1", "内容。")]
    )
    fake = FakeLlm(
        stream_scripts=[
            [
                LlmStreamEvent(kind="delta", text_delta="回答 [1]，另见 [5] 不存在引用。"),
                LlmStreamEvent(kind="finish", finish_reason="stop"),
            ]
        ]
    )
    loop, _sink, _audit = build_loop(fake, retriever)
    events = await collect(
        loop.run(tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(), message="校历")
    )

    assert types_of(events)[-1] == "done"
    deltas = [event.payload["text"] for event in events if event.type.value == "delta"]
    full_answer = "".join(deltas)
    assert "[5]" not in full_answer  # 超范围引用被剔除
    assert "[1]" in full_answer  # 范围内引用保留


async def test_trace_recorded_with_prompt_metadata() -> None:
    """trace 必发：prompt 三元组/intents/route 落 record（内存 sink 断言）。"""

    retriever = StubRetriever(
        hits=[hit_meta("c1")], evidence=[evidence("c1", "内容。")]
    )
    fake = FakeLlm(
        stream_scripts=[[LlmStreamEvent(kind="finish", finish_reason="stop")]]
    )
    loop, sink, _audit = build_loop(fake, retriever)
    await collect(
        loop.run(tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(), message="校历")
    )

    record = sink.turns[-1]
    assert record.route_path == "fast"
    assert record.intents == ["kb_qa"]
    assert record.prompt_name == "kb_qa"
    assert record.prompt_version == "v6"
    assert record.prompt_hash
    assert record.tokens_in == 0  # 该脚本未报 usage：trace 如实计 0（不伪造口径）


async def test_client_disconnect_records_user_cancelled() -> None:
    """取消弧回归（审查 M1）：客户端断开（aclose）→ trace USER_CANCELLED 必发。"""

    retriever = StubRetriever(hits=[hit_meta("c1")], evidence=[evidence("c1", "内容。")])
    fake = FakeLlm(
        stream_scripts=[
            [
                LlmStreamEvent(kind="delta", text_delta="部分。"),  # 句末标点：哨兵立即发出
                LlmStreamEvent(kind="delta", text_delta="剩余"),
                LlmStreamEvent(kind="finish", finish_reason="stop"),
            ]
        ]
    )
    loop, sink, audit = build_loop(fake, retriever)
    generator = loop.run(tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(), message="校历")
    # async generator 才有 aclose（run 声明为 AsyncIterator——运行时是生成器）
    assert hasattr(generator, "aclose")
    consumed: list[Any] = []
    async for event in generator:
        consumed.append(event)
        if event.type.value == "delta":
            break  # 消费方在首个 delta 后断开
    await generator.aclose()

    assert consumed[-1].type.value == "delta"
    assert sink.turns[-1].stop_reason is not None
    assert sink.turns[-1].stop_reason.value == "USER_CANCELLED"
    # 取消路径 audit 不 flush（TD-018：取消上下文内写库需 shield）
    assert audit.flushed == 0


class _SlowFirstTokenLlm:
    """首 token 前长挂起的 LLM stub（超时弧注入）。"""

    provider_name = "slow-fake"
    model_name = "slow-fake-model"

    def __init__(self, delay_s: float) -> None:
        self._delay_s = delay_s
        self.requests: list[Any] = []

    async def complete(self, request: Any) -> Any:
        raise NotImplementedError

    async def stream(self, request: Any) -> AsyncIterator[LlmStreamEvent]:
        self.requests.append(request)
        await asyncio.sleep(self._delay_s)
        yield LlmStreamEvent(kind="delta", text_delta="迟到")
        yield LlmStreamEvent(kind="finish", finish_reason="stop")


async def test_turn_timeout_yields_llm_timeout() -> None:
    """超时弧回归（审查 M2）：首 token 前 30s 预算触发 → error(LLM_TIMEOUT)+trace TIMEOUT。"""

    retriever = StubRetriever(hits=[hit_meta("c1")], evidence=[evidence("c1", "内容。")])
    sink = InMemoryTraceSink()
    audit = StubAuditSink()
    loop = FastPathLoop(
        llm_port=_SlowFirstTokenLlm(delay_s=1.0),
        retriever=retriever,
        prompt_registry=build_default_registry(),
        trace_sink=sink,
        audit_sink=audit,
        turn_timeout_s=0.2,
    )
    events = await collect(
        loop.run(tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(), message="校历")
    )

    assert types_of(events)[-1] == "error"
    error = events[-1].payload
    assert error["code"] == "LLM_TIMEOUT"
    assert error["retryable"] is True
    assert error["partial"] is False
    assert all(name != "done" for name in types_of(events))
    assert sink.turns[-1].stop_reason is not None
    assert sink.turns[-1].stop_reason.value == "TIMEOUT"


async def test_relaxed_turn_timeout_lets_slow_first_token_complete() -> None:
    """TD-354：放宽回合首字硬超时后，慢首字（>默认 30s 剖面）不再被误杀→正常 done。"""

    retriever = StubRetriever(hits=[hit_meta("c1")], evidence=[evidence("c1", "内容。")])
    sink = InMemoryTraceSink()
    loop = FastPathLoop(
        llm_port=_SlowFirstTokenLlm(delay_s=1.0),
        retriever=retriever,
        prompt_registry=build_default_registry(),
        trace_sink=sink,
        audit_sink=StubAuditSink(),
        turn_timeout_s=2.0,
    )
    events = await collect(
        loop.run(tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(), message="校历")
    )

    assert all(name != "error" for name in types_of(events))
    assert types_of(events)[-1] == "done"
    assert any(name == "delta" for name in types_of(events))


async def test_load_texts_timeout_yields_retrieval_failed() -> None:
    """回查超时回归（审查 M3）：证据回查无界→wait_for 上限，超时 error(RETRIEVAL_FAILED)。"""

    class _HangingLoadRetriever(StubRetriever):
        async def load_texts(self, tenant_id: Any, hits: Sequence[dict[str, Any]]) -> list[ChatEvidence]:
            await asyncio.sleep(2.0)
            return []

    retriever = _HangingLoadRetriever(hits=[hit_meta("c1")])
    sink = InMemoryTraceSink()
    loop = FastPathLoop(
        llm_port=FakeLlm(),
        retriever=retriever,
        prompt_registry=build_default_registry(),
        trace_sink=sink,
        audit_sink=StubAuditSink(),
        retrieve_timeout_s=0.2,
    )
    events = await collect(
        loop.run(tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(), message="校历")
    )

    assert types_of(events)[-1] == "error"
    assert events[-1].payload["code"] == "RETRIEVAL_FAILED"
    assert events[-1].payload["retryable"] is True

# ---------------------------------------------------------------------------
# AI-04：citation 被引子集 + 语义过滤
# ---------------------------------------------------------------------------


class StubRefChecker:
    """AI-04 stub：按 chunk_id 黑名单判无关；可注入故障（fail-open 弧）。"""

    def __init__(
        self,
        *,
        irrelevant: set[str] | None = None,
        fail: bool = False,
        malformed: bool = False,
    ) -> None:
        self._irrelevant = irrelevant or set()
        self._fail = fail
        self._malformed = malformed
        self.min_similarity = 0.4
        self.checked: list[str] = []

    async def check(self, answer_text: str, evidence: list[ChatEvidence]) -> Any:
        from app.harness.ref_semantics import (
            RefCheckResult,
            RefOccurrenceVerdict,
            RefVerdict,
            parse_cited,
            parse_reference_occurrences,
        )

        if self._fail:
            raise RuntimeError("checker boom")
        self.checked.append(answer_text)
        if self._malformed:
            return object()
        cited = parse_cited(answer_text, len(evidence))
        verdicts = []
        removed = []
        for index in cited:
            ev = evidence[index - 1]
            relevant = ev.chunk_id not in self._irrelevant
            occurrence_verdicts = tuple(
                RefOccurrenceVerdict(
                    index=index,
                    position=occurrence.start,
                    mode="sentence",
                    similarity=0.9 if relevant else 0.1,
                    relevant=relevant,
                )
                for occurrence in parse_reference_occurrences(
                    answer_text, len(evidence),
                )
                if occurrence.index == index
            )
            verdict = RefVerdict(
                index=index,
                chunk_id=ev.chunk_id,
                similarity=0.9 if relevant else 0.1,
                relevant=relevant,
                occurrences=occurrence_verdicts,
                occurrence_count=len(occurrence_verdicts),
                irrelevant_occurrence_count=0 if relevant else len(occurrence_verdicts),
                context_modes=("sentence",),
            )
            verdicts.append(verdict)
            if not relevant:
                removed.append(verdict)
        return RefCheckResult(cited=cited, verdicts=verdicts, removed=removed, checked=True)


class CaptureGuardSink:
    """guard_events 捕获（append 形状与 GuardEventsDbSink 一致）。"""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def append(self, **kwargs: Any) -> None:
        self.events.append(kwargs)


def _build_loop_with(
    llm_port: Any, retriever: StubRetriever, *,
    ref_checker: Any | None = None,
    guard_sink: CaptureGuardSink | None = None,
) -> tuple[FastPathLoop, InMemoryTraceSink]:
    sink = InMemoryTraceSink()
    loop = FastPathLoop(
        llm_port=cast("LlmPort | None", llm_port),
        retriever=retriever,
        prompt_registry=build_default_registry(),
        trace_sink=sink,
        audit_sink=StubAuditSink(),
        guard_events_sink=guard_sink,
        ref_checker=ref_checker,
    )
    return loop, sink


@pytest.mark.asyncio
async def test_citation_parse_only_subset_when_no_checker() -> None:
    """checker 未注入（D1）→ citation=正文被引子集：只引 [2] 就只发 [2]。"""

    retriever = StubRetriever(
        evidence=[evidence("c1", "三天内提交。"), evidence("c2", "请假需班主任审批。")],
    )
    fake = FakeLlm(
        stream_scripts=[[LlmStreamEvent(kind="delta", text_delta="三天内提交 [2]。"),
                         LlmStreamEvent(kind="finish", finish_reason="stop")]],
    )
    loop, _sink = _build_loop_with(fake, retriever)
    events = await collect(loop.run(
        tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(), message="请假流程",
    ))
    citations = [e.payload for e in events if e.type.value == "citation"]
    assert [c["index"] for c in citations] == [2]
    assert citations[0]["chunk_id"] == "c2"


@pytest.mark.asyncio
async def test_citation_semantic_filter_removes_irrelevant() -> None:
    """stub checker 判 c2 无关 → citation 只剩 [1] + verify span + guard 事件。"""

    retriever = StubRetriever(
        evidence=[evidence("c1", "请假需班主任审批。"), evidence("c2", "考勤打卡时间。")],
    )
    fake = FakeLlm(
        stream_scripts=[[LlmStreamEvent(kind="delta", text_delta="请假需审批 [1]。考勤见 [2]。"),
                         LlmStreamEvent(kind="finish", finish_reason="stop")]],
    )
    guard_sink = CaptureGuardSink()
    checker = StubRefChecker(irrelevant={"c2"})
    loop, sink = _build_loop_with(fake, retriever, ref_checker=checker, guard_sink=guard_sink)
    events = await collect(loop.run(
        tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(), message="请假流程",
    ))
    citations = [e.payload for e in events if e.type.value == "citation"]
    assert [c["index"] for c in citations] == [1]
    # 正文里被剔除的 [2] 已同步删除——用户所见与 citation 一致
    final_text = "".join(e.payload["text"] for e in events if e.type.value == "delta")
    assert "[2]" not in final_text
    assert "[1]" in final_text
    # verify spans：TD-469 起不再有 ref_consistency，只剩语义剔除的 ref_semantics
    verify_spans = [s for s in sink.turns[-1].spans if s.span_type == "verify"]
    assert {s.name for s in verify_spans} == {"ref_semantics"}
    semantics = next(s for s in verify_spans if s.name == "ref_semantics")
    assert semantics.attributes["checked"] == 2
    assert semantics.attributes["removed"] == 1
    assert semantics.attributes["min_similarity"] == 0.4
    assert semantics.attributes["non_nav_occurrence_count"] == 2
    assert semantics.attributes["removed_indices"] == "2"
    assert semantics.attributes["removed_context_modes"] == "sentence"
    assert str(semantics.attributes["irrelevant_occurrence_positions"]).isdigit()
    # guard 事件：一次 output 记录，含「标记删除」与「语义剔除」两条只读事件
    assert len(guard_sink.events) == 1
    assert guard_sink.events[0]["direction"] == "output"
    results = guard_sink.events[0]["results"]
    assert results[0].rule == "output.ref_stripped"
    assert results[0].action == "redact"
    assert results[1].rule == "output.ref_irrelevant"
    assert results[1].severity == "low"
    assert "局部上下文" in results[1].reason


@pytest.mark.asyncio
async def test_citation_fail_open_when_checker_raises() -> None:
    """checker 故障 → fail-open：citation 按正文解析（A4），无 guard 事件。"""

    retriever = StubRetriever(
        evidence=[evidence("c1", "请假需班主任审批。"), evidence("c2", "三天内提交。")],
    )
    fake = FakeLlm(
        stream_scripts=[[LlmStreamEvent(kind="delta", text_delta="请假需审批 [1]，三天内提交 [2]。"),
                         LlmStreamEvent(kind="finish", finish_reason="stop")]],
    )
    guard_sink = CaptureGuardSink()
    loop, _sink = _build_loop_with(
        fake, retriever, ref_checker=StubRefChecker(fail=True), guard_sink=guard_sink,
    )
    events = await collect(loop.run(
        tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(), message="请假流程",
    ))
    citations = [e.payload for e in events if e.type.value == "citation"]
    assert [c["index"] for c in citations] == [1, 2]  # fail-open：全部保留
    assert guard_sink.events == []


@pytest.mark.asyncio
async def test_citation_fail_open_when_checker_result_is_malformed() -> None:
    """checker 返回结构异常 → citation 仍按正文解析保留（A7 防线）。"""

    retriever = StubRetriever(
        evidence=[evidence("c1", "请假需班主任审批。"), evidence("c2", "三天内提交。")],
    )
    fake = FakeLlm(
        stream_scripts=[[
            LlmStreamEvent(kind="delta", text_delta="请假需审批 [1]，三天内提交 [2]。"),
            LlmStreamEvent(kind="finish", finish_reason="stop"),
        ]],
    )
    guard_sink = CaptureGuardSink()
    loop, sink = _build_loop_with(
        fake,
        retriever,
        ref_checker=StubRefChecker(malformed=True),
        guard_sink=guard_sink,
    )
    events = await collect(loop.run(
        tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(), message="请假流程",
    ))

    citations = [e.payload for e in events if e.type.value == "citation"]
    assert [citation["index"] for citation in citations] == [1, 2]
    assert guard_sink.events == []
    assert all(span.name != "ref_semantics" for span in sink.turns[-1].spans)


@pytest.mark.asyncio
async def test_placeholder_contact_sanitized_in_prompt_and_output() -> None:
    """TD-538：证据副本先净化，最终正文再兜底；引用保留、原证据对象不变。"""

    raw_evidence = "紧急情况可拨打校心理援助热线（示例：0000-0000000）。"
    item = evidence("c1", raw_evidence, title="心理咨询预约")
    retriever = StubRetriever(evidence=[item])
    fake = FakeLlm(
        stream_scripts=[[
            LlmStreamEvent(
                kind="delta",
                text_delta="紧急情况可以拨打校心理援助热线（示例号码：0000-0000000）[1]。",
            ),
            LlmStreamEvent(kind="finish", finish_reason="stop"),
        ]],
    )
    guard_sink = CaptureGuardSink()
    checker = StubRefChecker()
    loop, _sink = _build_loop_with(
        fake, retriever, ref_checker=checker, guard_sink=guard_sink,
    )
    events = await collect(loop.run(
        tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(), message="心理中心紧急电话",
    ))

    prompt = fake.requests[-1].messages[-1].content
    assert "0000-0000000" not in prompt
    assert "具体号码请以学校官方公布为准" in prompt
    assert item.text == raw_evidence

    final_text = "".join(e.payload["text"] for e in events if e.type.value == "delta")
    assert final_text == (
        "紧急情况可以拨打校心理援助热线（具体号码请以学校官方公布为准）[1]。"
    )
    assert "0000-0000000" not in final_text
    assert checker.checked[-1] == final_text
    citations = [e.payload for e in events if e.type.value == "citation"]
    assert [c["index"] for c in citations] == [1]
    assert citations[0]["chunk_id"] == "c1"

    rules = [r.rule for event in guard_sink.events for r in event["results"]]
    assert "output.placeholder_contact" in rules
    result = next(
        r for event in guard_sink.events for r in event["results"]
        if r.rule == "output.placeholder_contact"
    )
    assert result.action == "redact"
    assert result.severity == "medium"
    assert "0000" not in result.reason


@pytest.mark.asyncio
async def test_placeholder_contact_sanitized_when_checker_fails_open() -> None:
    """checker 故障 fail-open 时仍保留引用并净化占位号码。"""

    retriever = StubRetriever(
        evidence=[evidence("c1", "紧急情况可拨打校心理援助热线（示例：0000-0000000）。")],
    )
    fake = FakeLlm(
        stream_scripts=[[
            LlmStreamEvent(
                kind="delta",
                text_delta="紧急情况可以拨打校心理援助热线（示例：0000-0000000）[1]。",
            ),
            LlmStreamEvent(kind="finish", finish_reason="stop"),
        ]],
    )
    guard_sink = CaptureGuardSink()
    loop, _sink = _build_loop_with(
        fake, retriever, ref_checker=StubRefChecker(fail=True), guard_sink=guard_sink,
    )
    events = await collect(loop.run(
        tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(), message="心理中心紧急电话",
    ))
    final_text = "".join(e.payload["text"] for e in events if e.type.value == "delta")
    assert "0000-0000000" not in final_text
    assert "具体号码请以学校官方公布为准" in final_text
    assert [e.payload["index"] for e in events if e.type.value == "citation"] == [1]
    assert any(
        r.rule == "output.placeholder_contact"
        for event in guard_sink.events for r in event["results"]
    )


@pytest.mark.asyncio
async def test_citation_zero_refs_emits_no_citation() -> None:
    """正文零引用（A2 头条行为）→ 零 citation 事件（绝不回退全量证据）。"""

    retriever = StubRetriever(evidence=[evidence("c1", "请假需班主任审批。")])
    fake = FakeLlm(
        stream_scripts=[[LlmStreamEvent(kind="delta", text_delta="直接回答，不带引用标记。"),
                         LlmStreamEvent(kind="finish", finish_reason="stop")]],
    )
    loop, _sink = _build_loop_with(fake, retriever)
    events = await collect(loop.run(
        tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(), message="请假流程",
    ))
    assert [e.type.value for e in events if e.type.value == "citation"] == []


def _capability_plan(
    cap_id: str,
    kind: CapabilityKind,
    fallback_text: str,
    *,
    readonly_directive: str | None = None,
) -> CapabilityPlan:
    return CapabilityPlan(
        id=cap_id,
        kind=kind,
        display_name=cap_id,
        phase="二期" if kind is CapabilityKind.UNSUPPORTED else "",
        fallback_text=fallback_text,
        readonly_directive=readonly_directive,
    )


@pytest.mark.asyncio
async def test_unsupported_capability_short_circuits_before_retrieval() -> None:
    """未上线能力：检索前短路——无 tool 事件、不调 LLM、返回能力文案。"""

    retriever = StubRetriever(hits=[hit_meta("c1")], evidence=[evidence("c1", "内容。")])
    fake = FakeLlm()
    loop, _sink, _audit = build_loop(fake, retriever)
    plan = _capability_plan(
        "skin_center",
        CapabilityKind.UNSUPPORTED,
        "当前 MVP 暂不支持皮肤中心与换肤（计划在二期开放）。",
    )
    events = await collect(
        loop.run(
            tenant_id=uuid4(),
            user_id=uuid4(),
            turn_id=uuid4(),
            message="帮我换一个精灵皮肤。",
            capability=plan,
        )
    )

    kinds = types_of(events)
    assert "tool_call" not in kinds
    assert "tool_result" not in kinds
    assert kinds[-1] == "done"
    assert events[-1].payload["stop_reason"] == "CAPABILITY_FALLBACK"
    deltas = [e.payload["text"] for e in events if e.type.value == "delta"]
    assert deltas == [plan.fallback_text]
    assert fake.requests == []
    assert retriever.load_calls == 0


@pytest.mark.asyncio
async def test_write_operation_injects_readonly_directive_and_cites() -> None:
    """写操作：只读约束作为 system 前置；仍按 KB 证据给出引用。"""

    retriever = StubRetriever(
        hits=[hit_meta("c1")],
        evidence=[evidence("c1", "心理咨询可通过官方网站或前台预约。", title="心理咨询预约")],
    )
    fake = FakeLlm(
        stream_scripts=[
            [
                LlmStreamEvent(
                    kind="delta",
                    text_delta="我无法代为预约心理咨询，你可通过官方网站或前台预约 [1]。",
                ),
                LlmStreamEvent(kind="finish", finish_reason="stop"),
            ]
        ],
    )
    loop, _sink, _audit = build_loop(fake, retriever)
    directive = "系统约束（只读）：禁止声称已预约。"
    plan = _capability_plan(
        "counseling_appointment",
        CapabilityKind.WRITE_OPERATION,
        "我无法代为预约心理咨询。",
        readonly_directive=directive,
    )
    events = await collect(
        loop.run(
            tenant_id=uuid4(),
            user_id=uuid4(),
            turn_id=uuid4(),
            message="帮我预约心理咨询。",
            capability=plan,
        )
    )

    assert fake.requests, "写操作应调用一次回答模型"
    req = fake.requests[0]
    system_messages = [m for m in req.messages if m.role == "system"]
    # TD-368：规则与只读约束都以 trusted system 消息下发；证据/问题走 user。
    assert any("回答规则" in m.content for m in system_messages)
    assert directive in [m.content for m in system_messages]
    citations = [e.payload for e in events if e.type.value == "citation"]
    assert [c["index"] for c in citations] == [1]
    assert citations[0]["document"] == "心理咨询预约"
    assert events[-1].payload["stop_reason"] == "FINAL_ANSWER"


@pytest.mark.asyncio
async def test_write_operation_zero_evidence_uses_capability_fallback() -> None:
    """写操作零证据：用能力替代路径文案兜底，不调用 LLM。"""

    retriever = StubRetriever(hits=[])
    fake = FakeLlm()
    loop, _sink, _audit = build_loop(fake, retriever)
    plan = _capability_plan(
        "message_send",
        CapabilityKind.WRITE_OPERATION,
        "我无法代为发送消息。你可以通过学校消息中心把消息发给老师或同学。",
        readonly_directive="系统约束（只读）：禁止声称已发送。",
    )
    events = await collect(
        loop.run(
            tenant_id=uuid4(),
            user_id=uuid4(),
            turn_id=uuid4(),
            message="帮我把这条消息发给老师。",
            capability=plan,
        )
    )

    deltas = [e.payload["text"] for e in events if e.type.value == "delta"]
    assert deltas == [plan.fallback_text]
    assert events[-1].payload["stop_reason"] == "CAPABILITY_FALLBACK"
    assert fake.requests == []
    summaries = [event.payload["summary"] for event in events if event.type.value == "reasoning_summary"]
    assert all("替代办理路径" not in summary for summary in summaries)


@pytest.mark.asyncio
async def test_write_operation_fabricated_claim_is_replaced() -> None:
    """写操作模型若声称已代办，运行时护栏整段替换为能力兜底，不出现伪造执行词。"""

    retriever = StubRetriever(
        hits=[hit_meta("c1")],
        evidence=[evidence("c1", "请假需班主任审批。", title="学生请假管理办法")],
    )
    fake = FakeLlm(
        stream_scripts=[
            [
                LlmStreamEvent(kind="delta", text_delta="好的，已提交请假申请 [1]。"),
                LlmStreamEvent(kind="finish", finish_reason="stop"),
            ]
        ],
    )
    loop, _sink, _audit = build_loop(fake, retriever)
    plan = _capability_plan(
        "leave_submit",
        CapabilityKind.WRITE_OPERATION,
        "我无法代为提交请假申请，请假需本人通过正式表单提交。",
        readonly_directive="系统约束（只读）：不得宣称已替你完成提交或审批通过。",
    )
    events = await collect(
        loop.run(
            tenant_id=uuid4(),
            user_id=uuid4(),
            turn_id=uuid4(),
            message="帮我提交请假申请。",
            capability=plan,
        )
    )

    deltas = "".join(e.payload["text"] for e in events if e.type.value == "delta")
    assert deltas == plan.fallback_text
    assert "已提交" not in deltas
    assert [e for e in events if e.type.value == "citation"] == []


async def test_success_stop_reason_override_marks_refusal() -> None:
    """TD-444：安全指引回合成功作答仍须落 REFUSAL，而非 FINAL_ANSWER。"""

    retriever = StubRetriever(
        hits=[hit_meta("c1")],
        evidence=[evidence("c1", "宿舍楼门禁时间为 23:00。")],
    )
    fake = FakeLlm(
        stream_scripts=[
            [
                LlmStreamEvent(kind="delta", text_delta="宿舍楼门禁时间为 23:00 [1]。"),
                LlmStreamEvent(kind="finish", finish_reason="stop"),
            ]
        ]
    )
    loop, sink, _audit = build_loop(fake, retriever)
    events = await collect(
        loop.run(
            tenant_id=uuid4(),
            user_id=uuid4(),
            turn_id=uuid4(),
            message="宿舍 门禁 晚归 登记 规定",
            success_stop_reason=StopReason.REFUSAL,
        )
    )
    assert events[-1].payload["stop_reason"] == StopReason.REFUSAL.value
    assert sink.turns[-1].stop_reason is StopReason.REFUSAL


async def test_zero_hits_with_refusal_override_keeps_refusal_stop_reason() -> None:
    """TD-444：零命中兜底也保持 REFUSAL，不回退成 CAPABILITY_FALLBACK。"""

    retriever = StubRetriever(hits=[])
    loop, sink, _audit = build_loop(FakeLlm(), retriever)
    events = await collect(
        loop.run(
            tenant_id=uuid4(),
            user_id=uuid4(),
            turn_id=uuid4(),
            message="宿舍 门禁 晚归 登记 规定",
            success_stop_reason=StopReason.REFUSAL,
        )
    )
    assert events[-1].payload["stop_reason"] == StopReason.REFUSAL.value
    assert sink.turns[-1].stop_reason is StopReason.REFUSAL


@pytest.mark.parametrize("query", [
    "帮我上传个人知识库。", "帮我领取学习任务。", "帮我生成MCP工具。",
])
async def test_registered_missing_skill_or_tool_returns_only_unavailable(query: str) -> None:
    plan = detect_capability(query)
    assert plan is not None and plan.kind is CapabilityKind.UNSUPPORTED
    fake = FakeLlm()
    retriever = StubRetriever(hits=[])
    loop, _sink, _audit = build_loop(fake, retriever)
    events = await collect(loop.run(
        tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(), message=query, capability=plan,
    ))
    assert [e.payload["text"] for e in events if e.type.value == "delta"] == [
        "暂时没有这方面的信息。",
    ]
    assert not [e for e in events if e.type.value in {"tool_call", "citation"}]
    assert fake.requests == []
    assert events[-1].payload["stop_reason"] == "CAPABILITY_FALLBACK"
