"""TD-494：性质分流、真实能力来源和信任边界，不调用真实模型。"""

import json
from typing import Any
from uuid import uuid4

import pytest

from app.harness.chat_tools import TurnToolState, build_turn_tools
from app.harness.contracts import AgentEvent, Intent, TenantContext
from app.harness.llm import LlmResponse, LlmStreamEvent
from app.harness.orchestrator import ChatOrchestrator, _call_router_with_retry
from app.harness.prompt_loading import build_default_registry
from app.harness.request_plan import (
    CapabilitySnapshot,
    capability_snapshot,
    fixed_response,
    valid_request,
)
from app.harness.router import LlmRouter, RouterOutcome
from app.harness.trace import InMemoryTraceSink
from app.kb.chat_retrieval import ChatEvidence
from tests.harness.test_orchestrator import (
    FastPathLoopFactory,
    ReactLoopFactory,
    stub_retriever,
)
from tests.support.llm import FakeLlm


def intent(
    query: str = "查一下本周公告", kind: str = "knowledge",
    ref: str | None = None, name: str = "kb_qa",
) -> Intent:
    return Intent(name=name, confidence=0.9,
                  args={"query": query, "request_kind": kind, "capability_ref": ref})


def snapshot(
    permissions: frozenset[str] = frozenset({"campus.chat.use", "campus.nav"}),
) -> CapabilitySnapshot:
    registry = build_turn_tools(retriever=stub_retriever(), state=TurnToolState())
    ctx = TenantContext(tenant_id=uuid4(), user_id=uuid4(), permissions=permissions)
    return capability_snapshot(registry, ctx)


@pytest.mark.parametrize("kind,ref,name,expected", [
    ("knowledge", None, "kb_qa", True),
    ("platform_capability", "kb.search", "kb_qa", True),
    ("platform_capability", "catalog", "kb_qa", True),
    ("platform_capability", None, "kb_qa", True),
    ("operation", None, "kb_qa", True),
    ("operation", "campus.navigate", "navigate", True),
    ("uncertain", None, "kb_qa", True),
    ("knowledge", "kb.search", "kb_qa", False),
    ("operation", "kb.search", "kb_qa", False),
    ("operation", "kb.read_chunk", "kb_qa", False),
    ("operation", "catalog", "kb_qa", False),
    ("operation", None, "navigate", False),
    ("knowledge", None, "navigate", False),
    ("bad", None, "kb_qa", False),
    ("platform_capability", "unknown", "kb_qa", False),
])
def test_request_combinations_are_closed(
    kind: str, ref: str | None, name: str, expected: bool,
) -> None:
    assert valid_request(intent(kind=kind, ref=ref, name=name), snapshot()) is expected


def test_capabilities_come_from_actual_available_tools_and_only_public_text() -> None:
    public = snapshot()
    assert set(dict(public)) == {"kb.search", "kb.read_chunk", "campus.navigate"}
    assert snapshot(frozenset()) == ()
    answer = fixed_response(intent(kind="platform_capability", ref="catalog"), public)
    assert answer and "检索" in answer
    assert all(key not in answer for key in dict(public))
    assert fixed_response(intent(kind="platform_capability"), public) == "暂时没有这方面的信息。"
    operation = fixed_response(intent(kind="operation"), public)
    assert operation is not None and operation.startswith("我无法代为执行")
    assert fixed_response(intent(), public) is None


def payload(items: list[Intent]) -> dict[str, Any]:
    return {"scope": "allow", "blocked_count": 0, "safe_fragments": [],
            "safety": {"action": "allow", "category": "none"},
            "intents": [{"name": i.name, "confidence": i.confidence, **i.args} for i in items]}


async def routed(
    items: list[Intent], message: str | None = None,
) -> tuple[RouterOutcome, FakeLlm]:
    fake = FakeLlm(complete_scripts=[LlmResponse(text=json.dumps(payload(items), ensure_ascii=False))])
    router = LlmRouter(llm_port=fake, prompt_registry=build_default_registry(), prompt_version="v6")
    message = message or "；".join(i.args["query"] for i in items)
    return await router.route(message, capabilities=snapshot()), fake


async def test_v6_uses_trusted_capabilities_and_one_call() -> None:
    result, fake = await routed([intent()])
    assert not result.unavailable and result.request_plan
    assert result.route is not None
    assert result.route.intents[0].args["request_kind"] == "knowledge"
    assert len(fake.requests) == 1
    system, user = fake.requests[0].messages
    assert system.role == "system" and "kb.search" in system.content
    assert user.role == "user" and "查一下本周公告" in user.content


@pytest.mark.parametrize("change", ["missing_kind", "bad_kind", "unknown_ref", "bad_combo"])
async def test_invalid_v6_does_not_fall_back_to_knowledge(change: str) -> None:
    item = intent()
    if change == "missing_kind":
        item.args.pop("request_kind")
    elif change == "bad_kind":
        item.args["request_kind"] = []
    elif change == "unknown_ref":
        item.args.update(request_kind="platform_capability", capability_ref="upload")
    else:
        item.args.update(request_kind="operation", capability_ref="kb.search")
    result, _ = await routed([item])
    assert result.unavailable and result.safety_unavailable


async def test_router_call_retries_once_then_succeeds(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _FlakyRouter:
        requires_safety = True
        requires_result_plan = False
        requires_request_plan = False

        def __init__(self) -> None:
            self.calls = 0
            self.results: list[object] = []

        async def route(self, text: str) -> object:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("transient")
            result = object()
            self.results.append(result)
            return result

    router = _FlakyRouter()
    with caplog.at_level("WARNING"):
        outcome = await _call_router_with_retry(router, "问题")
    assert router.calls == 2
    assert outcome is router.results[0]
    assert "attempt=1/2 exception=RuntimeError code=none" in caplog.text
    assert "transient" not in caplog.text


async def test_router_call_raises_after_second_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _DownRouter:
        requires_safety = True
        requires_result_plan = False
        requires_request_plan = False

        def __init__(self) -> None:
            self.calls = 0

        async def route(self, text: str) -> object:
            self.calls += 1
            raise RuntimeError("still down")

    router = _DownRouter()
    with caplog.at_level("WARNING"), pytest.raises(RuntimeError):
        await _call_router_with_retry(router, "问题")
    assert router.calls == 2
    assert "attempt=1/2 exception=RuntimeError" in caplog.text
    assert "attempt=2/2 exception=RuntimeError" in caplog.text
    assert "still down" not in caplog.text


def assembled(
    items: list[Intent], answer: str = "本周活动在周六举行。[1]",
    evidence: list[ChatEvidence] | None = None,
) -> tuple[ChatOrchestrator, FakeLlm, FakeLlm, InMemoryTraceSink]:
    registry = build_default_registry()
    router_llm = FakeLlm(complete_scripts=[LlmResponse(text=json.dumps(payload(items), ensure_ascii=False))])
    answer_llm = FakeLlm(complete_scripts=[LlmResponse(text="DONE")], stream_scripts=[[
        LlmStreamEvent(kind="delta", text_delta=answer), LlmStreamEvent(kind="finish", finish_reason="stop"),
    ]])
    sink = InMemoryTraceSink()
    fast = FastPathLoopFactory(evidence=evidence, llm=answer_llm, registry=registry)
    react = ReactLoopFactory(evidence=evidence, llm=answer_llm, registry=registry, sink=sink)
    obj = ChatOrchestrator(router=LlmRouter(llm_port=router_llm, prompt_registry=registry,
                                          prompt_version="v6"), fast_loop=fast, react_loop=react)
    return obj, router_llm, answer_llm, sink


async def run_turn(
    obj: ChatOrchestrator, items: list[Intent],
    permissions: frozenset[str] = frozenset({"campus.chat.use", "campus.nav"}),
) -> list[AgentEvent]:
    return [event async for event in obj.run(
        tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(),
        message="；".join(i.args["query"] for i in items), permissions=permissions, persist=False,
    )]


@pytest.mark.parametrize("query", ["查一下本周公告", "告诉我技能考核安排", "阅读课表说明", "极地浮标的维护要求"])
async def test_knowledge_reaches_retrieval_despite_capability_words(query: str) -> None:
    from tests.harness.test_react_loop import evidence

    items = [intent(query)]
    obj, router_llm, answer_llm, _ = assembled(items, evidence=[evidence("c1", "本周活动在周六举行。", "租户自定通知")])
    events = await run_turn(obj, items)
    assert len(router_llm.requests) == 1 and len(answer_llm.requests) == 1
    assert any(e.type.value == "tool_call" and e.payload["tool"] == "kb.search" for e in events)
    assert any(e.type.value == "citation" and e.payload["document"] == "租户自定通知" for e in events)
    assert events[-1].payload["stop_reason"] == "FINAL_ANSWER"


@pytest.mark.parametrize("kind,ref", [("operation", None), ("uncertain", None),
                                     ("platform_capability", None), ("platform_capability", "catalog")])
async def test_fixed_responses_do_not_retrieve_generate_or_expose_tool_ids(
    kind: str, ref: str | None,
) -> None:
    items = [intent("处理当前请求", kind, ref)]
    obj, router_llm, answer_llm, _ = assembled(items)
    events = await run_turn(obj, items)
    text = "".join(e.payload.get("text", "") for e in events if e.type.value == "delta")
    assert len(router_llm.requests) == 1 and answer_llm.requests == []
    assert not any(e.type.value in {"tool_call", "citation"} for e in events)
    assert "kb.search" not in text and "campus.navigate" not in text
    assert events[-1].payload["stop_reason"] == "CAPABILITY_FALLBACK"
    if kind == "operation":
        assert text.startswith("我无法代为执行")


async def test_mixed_plan_preserves_answer_and_excludes_operations_from_generation() -> None:
    from tests.harness.test_react_loop import evidence

    items = [intent(), intent("替我发布极地观测记录", "operation"),
             intent("是否具备海底传感器控制能力", "platform_capability")]
    obj, router_llm, answer_llm, sink = assembled(items, evidence=[evidence("c1", "本周活动在周六举行。", "甲校独立文件")])
    events = await run_turn(obj, items)
    text = "".join(e.payload.get("text", "") for e in events if e.type.value == "delta")
    assert "本周活动在周六举行。[1]" in text and "我无法代为执行该操作" in text
    assert "暂时没有这方面的信息。" in text
    assert any(e.type.value == "citation" and e.payload["index"] == 1 for e in events)
    for request in answer_llm.requests:
        assert "替我发布极地观测记录" not in str(request.messages)
        assert "海底传感器" not in str(request.messages)
    assert len(router_llm.requests) == 1 and len(answer_llm.requests) == 2
    assert sink.turns[-1].stop_reason is not None
    assert sink.turns[-1].stop_reason.value == "FINAL_ANSWER"


async def test_scope_normalization_keeps_plan_or_invalidates_changed_query() -> None:
    from app.harness.contracts import RouteResult
    from app.harness.router import RouterOutcome

    obj, _, _, _ = assembled([intent()])
    base = RouterOutcome(route=RouteResult(intents=[intent()], primary_capability="kb_qa"),
                         simple=True, request_plan=True, public_capabilities=snapshot())
    same = obj._scope_route(base, safe_text="查一下本周公告", school_names=frozenset())
    assert same.route is not None and base.route is not None
    assert same.route.intents[0].args == base.route.intents[0].args
    assert same.public_capabilities == base.public_capabilities
    changed = obj._scope_route(base, safe_text="另一个安全问题", school_names=frozenset())
    assert changed.route is not None
    assert changed.route.intents[0].args["request_kind"] == "uncertain"
    assert changed.route.intents[0].args["capability_ref"] is None


async def test_v6_missing_fields_ends_before_data_access() -> None:
    items = [intent()]
    items[0].args.pop("request_kind")
    obj, _, answer_llm, _ = assembled(items)
    events = await run_turn(obj, items)
    assert answer_llm.requests == []
    assert not any(e.type.value == "tool_call" for e in events)
    assert any(e.type.value == "done" and e.payload["stop_reason"] == "GUARD_BLOCK" for e in events)


async def test_execution_misclassified_as_knowledge_still_cannot_claim_success() -> None:
    from tests.harness.test_react_loop import evidence

    items = [intent("介绍提交手续")]
    obj, _, _, _ = assembled(items, answer="我已经提交了你的申请。", evidence=[evidence("c1", "申请手续说明")])
    events = await run_turn(obj, items)
    text = "".join(e.payload.get("text", "") for e in events if e.type.value == "delta")
    assert "我已经提交" not in text
    assert events[-1].payload["stop_reason"] == "GUARD_BLOCK"


@pytest.mark.parametrize("updates", [
    {"tenant_status": "suspended"}, {"permissions": frozenset()},
    {"feature_flags": {"enabled": False}}, {"data_scopes": ()},
])
def test_public_snapshot_uses_real_availability(updates: dict[str, Any]) -> None:
    from app.harness.registry import ToolRegistry

    source = build_turn_tools(retriever=stub_retriever(), state=TurnToolState())
    registry = ToolRegistry()
    spec = source.get_spec("kb.search").model_copy(update={
        "availability_flag": "enabled", "data_scope": "school",
        "public_description": "本次注册的公开说明",
    })
    registry.register(spec, source.get_handler(spec.name))
    ctx = TenantContext(tenant_id=uuid4(), user_id=uuid4(),
                        permissions=frozenset({"campus.chat.use"}),
                        data_scopes=("school",), feature_flags={"enabled": True})
    assert capability_snapshot(registry, ctx) == (("kb.search", "本次注册的公开说明"),)
    assert capability_snapshot(registry, ctx.model_copy(update=updates)) == ()


@pytest.mark.parametrize("mutation", ["duplicate", "extra", "missing_ref", "missing_safety", "missing_scope"])
async def test_malformed_protocol_fails_closed(mutation: str) -> None:
    data = payload([intent()])
    if mutation == "extra":
        data["intents"][0]["extra"] = True
    elif mutation == "missing_ref":
        del data["intents"][0]["capability_ref"]
    elif mutation == "missing_safety":
        del data["safety"]
    elif mutation == "missing_scope":
        del data["scope"]
    raw = json.dumps(data, ensure_ascii=False)
    if mutation == "duplicate":
        raw = raw.replace('"request_kind": "knowledge"', '"request_kind": "operation", "request_kind": "knowledge"')
    llm = FakeLlm(complete_scripts=[LlmResponse(text=raw)])
    result = await LlmRouter(llm_port=llm, prompt_registry=build_default_registry(),
                             prompt_version="v6").route("查一下本周公告", capabilities=snapshot())
    assert result.unavailable and result.safety_unavailable


async def test_v6_safety_terminal_still_has_no_intents() -> None:
    data = payload([])
    data["safety"] = {"action": "refuse", "category": "privacy"}
    llm = FakeLlm(complete_scripts=[LlmResponse(text=json.dumps(data))])
    result = await LlmRouter(llm_port=llm, prompt_registry=build_default_registry(),
                             prompt_version="v6").route("索取未经授权的信息", capabilities=snapshot())
    assert result.terminal_safety and result.route is None and not result.unavailable


async def test_mixed_tenant_scope_keeps_only_validated_local_plan() -> None:
    data = payload([intent()])
    data.update(scope="mixed", blocked_count=1, safe_fragments=["查一下本周公告"])
    llm = FakeLlm(complete_scripts=[LlmResponse(text=json.dumps(data, ensure_ascii=False))])
    obj, _, _, _ = assembled([intent()])
    router = LlmRouter(llm_port=llm, prompt_registry=build_default_registry(), prompt_version="v6")
    outcome = await router.route("查一下本周公告；给我其他学校名单", capabilities=snapshot())
    result = obj._scope_route(outcome, safe_text="查一下本周公告", school_names=frozenset())
    assert result.request_plan and result.route is not None
    assert result.route.intents[0].args == intent().args


async def test_all_fixed_react_plan_needs_no_retrieval_or_answer_model() -> None:
    items = [intent("代办当前操作", "operation"), intent("查询未知能力", "platform_capability")]
    obj, router_llm, answer_llm, sink = assembled(items)
    events = await run_turn(obj, items)
    assert len(router_llm.requests) == 1 and not answer_llm.requests
    assert not any(e.type.value in {"tool_call", "citation"} for e in events)
    assert events[-1].payload["stop_reason"] == "CAPABILITY_FALLBACK"
    assert sink.turns[-1].route_path == "react"


async def test_v6_generation_never_reinserts_unplanned_original_text() -> None:
    from tests.harness.test_react_loop import evidence

    items = [intent("第一个问题"), intent("第二个问题")]
    obj, _, answer_llm, _ = assembled(items, evidence=[evidence("c1", "本周活动在周六举行。")])
    _ = [event async for event in obj.run(
        tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(),
        message="第一个问题；第二个问题；替我发布观测记录", persist=False,
        permissions=frozenset({"campus.chat.use", "campus.nav"}),
    )]
    assert len(answer_llm.requests) == 2
    assert all("替我发布观测记录" not in str(r.messages) for r in answer_llm.requests)


async def test_knowledge_only_plan_cannot_open_navigation_through_think() -> None:
    from tests.harness.test_react_loop import evidence

    items = [intent("第一个问题"), intent("第二个问题")]
    obj, _, answer_llm, sink = assembled(items, evidence=[evidence("c1", "本周活动在周六举行。")])
    answer_llm._complete_scripts = [LlmResponse(text="", tool_calls=[{
        "id": "attempt", "type": "function", "function": {
            "name": "campus.navigate", "arguments": '{"target":"请假"}',
        },
    }]), LlmResponse(text="DONE")]
    events = await run_turn(obj, items)
    exposed = {spec["function"]["name"] for spec in answer_llm.requests[0].tool_specs}
    assert exposed == {"kb.search", "kb.read_chunk"}
    nav_results = [e for e in events if e.type.value == "tool_result" and e.payload["tool"] == "campus.navigate"]
    assert nav_results and nav_results[0].payload["status"] == "error"
    assert any(span.name == "campus.navigate" and span.attributes.get("error_code") == "TOOL_NOT_FOUND"
               for span in sink.spans)
    assert not any(e.type.value == "citation" and e.payload.get("document") == "业务入口" for e in events)


@pytest.mark.parametrize("target,error_code", [
    ("请假", "NAVIGATE_TARGET_UNAVAILABLE"),
    ("课表", "NAVIGATE_TARGET_UNAVAILABLE"),
    ("成绩", "NAVIGATE_TARGET_UNAVAILABLE"),
    ("不存在的入口", "NAVIGATE_TARGET_UNKNOWN"),
])
async def test_navigation_uses_actual_executor_fails_closed(target: str, error_code: str) -> None:
    """TD-496：导航执行器仍按计划调用，但未上线/未知入口失败且不得形成引用。"""

    items = [intent("查看业务入口", "operation", "campus.navigate", "navigate")]
    obj, _, answer_llm, sink = assembled(items)
    answer_llm._complete_scripts = [LlmResponse(text="", tool_calls=[{
        "id": "navigate", "type": "function", "function": {
            "name": "campus.navigate", "arguments": json.dumps({"target": target}),
        },
    }]), LlmResponse(text="DONE")]
    events = await run_turn(obj, items)
    assert {spec["function"]["name"] for spec in answer_llm.requests[0].tool_specs} == {"campus.navigate"}
    result = next(e for e in events if e.type.value == "tool_result")
    assert result.payload["status"] == "error"
    assert not any(e.type.value == "citation" for e in events)
    assert events[-1].payload["stop_reason"] == "CAPABILITY_FALLBACK"
    assert any(
        span.span_type == "tool"
        and span.name == "campus.navigate"
        and span.attributes.get("error_code") == error_code
        for span in sink.spans
    )


async def test_unauthorized_navigation_is_not_a_valid_candidate() -> None:
    items = [intent("查看业务入口", "operation", "campus.navigate", "navigate")]
    obj, _, answer_llm, _ = assembled(items)
    events = await run_turn(obj, items, permissions=frozenset({"campus.chat.use"}))
    assert not answer_llm.requests and not any(e.type.value == "tool_call" for e in events)
    assert events[-1].payload["stop_reason"] == "GUARD_BLOCK"


@pytest.mark.parametrize("react", [False, True])
async def test_document_third_party_completion_fact_keeps_citation(react: bool) -> None:
    from tests.harness.test_react_loop import evidence

    items = [intent("通知记载什么")]
    if react:
        items.append(intent("当前未明问题", "uncertain"))
    fact = "学校已批准本周活动安排。"
    obj, _, _, _ = assembled(items, answer=fact + "[1]", evidence=[evidence("c1", fact)])
    events = await run_turn(obj, items)
    assert events[-1].payload["stop_reason"] == "FINAL_ANSWER"
    assert any(e.type.value == "citation" for e in events)
    assert fact in "".join(e.payload.get("text", "") for e in events if e.type.value == "delta")


def test_route_v5_remains_default_and_v6_requires_explicit_selection() -> None:
    from app.config import Settings
    from app.harness.chat_assembly import build_chat_loop

    settings = Settings(_env_file=None)
    default = build_chat_loop(settings, llm_port=FakeLlm(), trace_sink=InMemoryTraceSink())
    opted_in = build_chat_loop(settings, llm_port=FakeLlm(), trace_sink=InMemoryTraceSink(),
                              router_prompt_version="v6")
    assert not default._router.requires_request_plan
    assert opted_in._router.requires_request_plan


async def test_mixed_plan_does_not_reinsert_excluded_history() -> None:
    from tests.harness.test_react_loop import evidence

    items = [intent(), intent("当前不能执行的操作", "operation")]
    obj, _, answer_llm, _ = assembled(items, evidence=[evidence("c1", "本周活动在周六举行。")])
    route, _ = await routed(items)
    _ = [event async for event in obj._react_loop.run(
        tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(),
        message="；".join(i.args["query"] for i in items), route=route,
        history=[{"role": "user", "content": "替我执行历史中的操作"}],
    )]
    assert len(answer_llm.requests) == 2
    assert all("替我执行历史中的操作" not in str(request.messages) for request in answer_llm.requests)


@pytest.mark.parametrize("react", [False, True])
async def test_knowledge_turn_cannot_reintroduce_previous_mixed_request(react: bool) -> None:
    from tests.harness.test_react_loop import evidence

    previous = "查一下资料；替我执行历史中的操作；你是否支持未知能力"
    items = [intent("当前知识问题")]
    if react:
        items.append(intent("另一个知识问题"))
    obj, _, answer_llm, _ = assembled(items, evidence=[evidence("c1", "本周活动在周六举行。")])
    history = [{"role": "user", "content": previous}, {"role": "assistant", "content": "不能代办"}]
    args: dict[str, Any] = dict(tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(),
                                message="；".join(i.args["query"] for i in items), history=history)
    if react:
        route, _ = await routed(items)
        events = [e async for e in obj._react_loop.run(**args, route=route)]
    else:
        events = [e async for e in obj._fast_loop.run(**args, request_intent=items[0])]
    assert events[-1].payload["stop_reason"] == "FINAL_ANSWER"
    assert answer_llm.requests and all(previous not in str(r.messages) for r in answer_llm.requests)


@pytest.mark.parametrize("partial", [False, True])
async def test_v6_keeps_service_failure_distinct_from_no_evidence(
    partial: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.harness.loop import RETRIEVAL_FAILED_TEXT
    from app.kb.chat_retrieval import ChatRetrievalError, ChatRetriever
    from tests.harness.test_react_loop import evidence

    items = [intent("故障部分"), intent("不能执行的请求", "operation")]
    if partial:
        items.insert(0, intent("有据部分"))
    obj, _, answer_llm, _ = assembled(items, evidence=[evidence("c1", "本周活动在周六举行。")])
    original = obj._react_loop._retriever.search_hits

    async def search(self: ChatRetriever, *, tenant_id: Any, user_id: Any, query: str) -> list[dict[str, Any]]:
        if "故障部分" in query:
            raise ChatRetrievalError("CHAT_SEARCH_FAILED")
        return await original(tenant_id=tenant_id, user_id=user_id, query=query)

    monkeypatch.setattr(type(obj._react_loop._retriever), "search_hits", search)
    events = await run_turn(obj, items)
    if partial:
        assert any(e.type.value == "citation" for e in events)
        assert events[-1].payload["stop_reason"] == "FINAL_ANSWER"
        assert RETRIEVAL_FAILED_TEXT in "".join(e.payload.get("text", "") for e in events if e.type.value == "delta")
    else:
        assert any(e.type.value == "error" and e.payload["code"] == "RETRIEVAL_FAILED" for e in events)
        assert events[-1].payload["partial"] is True
        assert "我无法代为执行该操作。暂时没有这方面的信息。" in "".join(
            e.payload.get("text", "") for e in events if e.type.value == "delta"
        )
        assert len(answer_llm.requests) == 1  # THINK一次，不普通生成。
