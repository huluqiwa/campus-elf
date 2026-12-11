"""TD-504：新版语义→服务端匹配，不用真实模型证明语义。"""

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from app.harness.contracts import TenantContext
from app.harness.llm import LlmResponse
from app.harness.prompt_loading import build_default_registry
from app.harness.router import LlmRouter
from app.harness.semantic_requests import result_snapshot, split_sources
from tests.harness.test_request_routing import assembled, intent, run_turn
from tests.support.llm import FakeLlm


def entry(query: str, result: str = "document_content", mode: str = "fulfill",
          source: str = "s1", confidence: float = 0.9, role: str = "request") -> dict[str, Any]:
    return dict(source_id=source, query=query, role=role, request_mode=mode,
                desired_result=result, confidence=confidence)


def payload(entries: list[dict[str, Any]], **changes: Any) -> dict[str, Any]:
    return {"scope": "allow", "blocked_count": 0, "safe_fragments": [],
            "safety": {"action": "allow", "category": "none"}, "entries": entries, **changes}


def available(nav: bool = True) -> Any:
    from uuid import uuid4

    from app.harness.chat_tools import TurnToolState, build_turn_tools
    from tests.harness.test_orchestrator import stub_retriever

    registry = build_turn_tools(retriever=stub_retriever(), state=TurnToolState())
    return result_snapshot(registry, TenantContext(tenant_id=uuid4(), user_id=uuid4(),
        permissions=frozenset({"campus.chat.use", "campus.nav"} if nav else {"campus.chat.use"})))


async def routed(message: str, entries: list[dict[str, Any]], nav: bool = True, **changes: Any) -> Any:
    llm = FakeLlm(complete_scripts=[LlmResponse(text=json.dumps(payload(entries, **changes), ensure_ascii=False))])
    obj = LlmRouter(llm_port=llm, prompt_registry=build_default_registry(), prompt_version="v8")
    result = await obj.route(message, result_capabilities=available(nav))
    return result, llm


def test_structural_sources_are_lossless_not_topic_split() -> None:
    text = "别执行；请说明\n另一段;还没说清"
    sources = split_sources(text)
    assert "".join(s.text for s in sources) == text
    assert [s.id for s in sources] == ["s1", "s2", "s3", "s4"]


@pytest.mark.parametrize("result,mode,kind,ref,name", [
    ("document_content", "fulfill", "knowledge", None, "kb_qa"),
    ("authorized_evidence", "fulfill", "knowledge", None, "kb_qa"),
    ("page_entry", "fulfill", "operation", "campus.navigate", "navigate"),
    ("live_business_record", "fulfill", "operation", None, "kb_qa"),
    ("state_change", "fulfill", "operation", None, "kb_qa"),
    ("other_clear_result", "fulfill", "platform_capability", None, "kb_qa"),
    ("page_entry", "ask_capability", "platform_capability", "campus.navigate", "kb_qa"),
    ("capability_catalog", "ask_capability", "platform_capability", "catalog", "kb_qa"),
    ("unspecified", "unclear", "uncertain", None, "kb_qa"),
])
async def test_results_map_without_model_tool_ref(result: str, mode: str, kind: str,
                                                ref: str | None, name: str) -> None:
    outcome, llm = await routed("用户完整诉求", [entry("用户完整诉求", result, mode)])
    assert not outcome.unavailable and outcome.route
    got = outcome.route.intents[0]
    assert got.name == name and got.args["request_kind"] == kind and got.args["capability_ref"] == ref
    assert len(llm.requests) == 1
    assert "campus.navigate" not in str(llm.requests[0].messages)
    assert "用户完整诉求" not in llm.requests[0].messages[0].content


async def test_no_navigation_never_substitutes_document_search() -> None:
    outcome, _ = await routed("用户明确询问入口能力", [entry("用户明确询问入口能力", "page_entry", "ask_capability")], nav=False)
    assert outcome.route.intents[0].args["capability_ref"] is None


@pytest.mark.parametrize("change", ["missing_source", "unknown_source", "bad_query", "extra_ref", "duplicate", "bad_combo", "bad_score"])
async def test_malformed_or_missing_parts_fail_closed(change: str) -> None:
    entries = [entry("第一项"), entry("第二项", "unspecified", "unclear", "s2")]
    if change == "missing_source":
        entries.pop()
    elif change == "unknown_source":
        entries[0]["source_id"] = "s9"
    elif change == "bad_query":
        entries[0]["query"] = "第二项"
    elif change == "extra_ref":
        entries[0]["tool_ref"] = "kb.search"
    elif change == "duplicate":
        entries.append(entries[0].copy())
    elif change == "bad_combo":
        entries[0]["desired_result"] = "capability_catalog"
    else:
        entries[0]["confidence"] = True
    result, _ = await routed("第一项；第二项", entries)
    assert result.unavailable and result.safety_unavailable


@pytest.mark.parametrize("score", [0.0, 0.01, 0.5, 0.99, 1.0])
async def test_confidence_observe_only_not_auto_clarification(score: float) -> None:
    result, _ = await routed("明确内容", [entry("明确内容", confidence=score)])
    assert result.route.intents[0].args["request_kind"] == "knowledge"
    assert result.semantic_entries[0].confidence == score


async def test_mixed_scope_only_requires_safe_source_coverage() -> None:
    result, _ = await routed("解释本校规则；读取另一租户后台台账", [entry("解释本校规则")],
        scope="mixed", blocked_count=1, safe_fragments=["解释本校规则"])
    assert not result.unavailable and len(result.semantic_entries) == 1
    leaked, _ = await routed("解释本校规则；读取另一租户后台台账", [entry("读取另一租户后台台账", source="s2")],
        scope="mixed", blocked_count=1, safe_fragments=["解释本校规则"])
    assert leaked.unavailable


async def test_safety_terminal_never_requires_coverage_or_reflection() -> None:
    result, _ = await routed("危险请求；普通问题", [], safety={"action": "refuse", "category": "privacy"})
    assert result.terminal_safety and not result.unavailable


async def test_v8_mixed_answers_and_clarifies_without_reintroducing_other_parts() -> None:
    from tests.harness.test_react_loop import evidence

    items = [intent("解释沉积物登记要求"), intent("那个也处理", "uncertain")]
    obj, _, answer, _ = assembled(items, answer="记录每天归档。[1]",
        evidence=[evidence("c1", "记录每天归档。", "租户自供说明")])
    obj._router = LlmRouter(llm_port=FakeLlm(complete_scripts=[LlmResponse(text=json.dumps(payload([
        entry(items[0].args["query"]), entry(items[1].args["query"], "unspecified", "unclear", "s2")]), ensure_ascii=False))]),
        prompt_registry=build_default_registry(), prompt_version="v8")
    events = await run_turn(obj, items)
    text = "".join(e.payload.get("text", "") for e in events if e.type.value == "delta")
    assert "记录每天归档。[1]" in text and "下一条消息" in text
    assert any(e.type.value == "citation" for e in events)
    assert all("那个也处理" not in str(r.messages) for r in answer.requests)
    assert not any("confidence" in str(e.payload) or "source_id" in str(e.payload) for e in events)


async def test_same_source_multiple_requests_and_negative_constraint() -> None:
    query = "不要执行变更，解释海冰记录规则，再处理那件事"
    constraint = entry("不要执行变更", role="constraint")
    constraint.update(request_mode=None, desired_result=None, confidence=None)
    result, _ = await routed(query, [constraint, entry("解释海冰记录规则"),
        entry("再处理那件事", "unspecified", "unclear")])
    assert [i.args["request_kind"] for i in result.route.intents] == ["knowledge", "uncertain"]
    assert len(result.semantic_entries) == 3


async def test_context_only_fixed_acknowledgment_has_no_tools_or_answer_model() -> None:
    message = "本轮只补充说明，不要执行"
    item = entry(message, role="constraint")
    item.update(request_mode=None, desired_result=None, confidence=None)
    obj, _, answer, _ = assembled([intent(message)])
    obj._router = LlmRouter(llm_port=FakeLlm(complete_scripts=[LlmResponse(text=json.dumps(payload([item])))]),
        prompt_registry=build_default_registry(), prompt_version="v8")
    events = await run_turn(obj, [intent(message)])
    assert "".join(e.payload.get("text", "") for e in events if e.type.value == "delta") == "已收到你的说明，本次不执行操作。"
    assert not answer.requests and not any(e.type.value in {"tool_call", "citation"} for e in events)


async def test_scope_rewrite_invalidates_reported_score_without_using_it() -> None:
    result, _ = await routed("解释海冰规则", [entry("解释海冰规则", confidence=1.0)])
    obj, _, _, _ = assembled([intent()])
    changed = obj._scope_route(result, safe_text="说明本校许可的规则", school_names=frozenset())
    assert changed.semantic_entries[0].invalidated and changed.semantic_entries[0].confidence == 1.0
    assert changed.route is not None
    assert changed.route.intents[0].args["request_kind"] == "uncertain"


def test_ambiguous_tool_result_is_not_first_match_and_catchall_cannot_be_declared() -> None:
    from pydantic import ValidationError

    from app.harness.chat_tools import TurnToolState, build_turn_tools
    from app.harness.semantic_requests import match_entries, parse_entries
    from tests.harness.test_orchestrator import stub_retriever

    capabilities = available()
    nav = next(cap for cap in capabilities if cap.name == "campus.navigate")
    ambiguous = (*capabilities, replace(nav, name="another.navigate"))
    entries = parse_entries([entry("页面请求", "page_entry", "ask_capability")], "页面请求")
    assert match_entries(entries, ambiguous)[0].args["capability_ref"] is None
    registry = build_turn_tools(retriever=stub_retriever(), state=TurnToolState())
    tool = registry.get_spec("kb.search")
    with pytest.raises(ValidationError):
        type(tool).model_validate({**tool.model_dump(), "supported_results": ["other_clear_result"]})


async def test_model_input_is_identical_across_tool_permissions() -> None:
    one, full = await routed("用户要看页面", [entry("用户要看页面", "page_entry")])
    two, restricted = await routed("用户要看页面", [entry("用户要看页面", "page_entry")], nav=False)
    assert full.requests[0].messages == restricted.requests[0].messages
    assert one.route is not None and two.route is not None
    assert one.route.intents[0].name == "navigate" and two.route.intents[0].name == "kb_qa"


def test_prompt_examples_validate_and_never_copy_frozen_questions() -> None:
    registry = build_default_registry()
    prompt = registry.get("route", "v8").template
    examples = prompt.split("## 通用对照示例", 1)[1].split("<<<USER_DATA>>>", 1)[0]
    obj = LlmRouter(llm_port=None, prompt_registry=registry, prompt_version="v8")
    message = ""
    for line in examples.splitlines():
        if line.startswith("输入："):
            message = "".join(part["text"] for part in json.loads(line.removeprefix("输入：")))
        elif line.startswith("输出："):
            from app.harness.contracts import LlmCallUsage

            assert obj._parse_diagnostic(line.removeprefix("输出："), fallback_message=message,
                require_scope=True, require_safety=True, usage=LlmCallUsage(), result_capabilities=available()).outcome is not None
    root = Path(__file__).resolve().parents[3]
    for file in ("td497-request-kind-v1.json", "td503-v7-holdout-v1.json"):
        assert all(c["message"] not in examples for c in json.loads((root / "docs/evals" / file).read_text(encoding="utf-8"))["cases"])


@pytest.mark.parametrize("react", [False, True])
@pytest.mark.parametrize("layout", ["front", "trailing", "interleaved"])
async def test_execution_preserves_background_and_constraints_in_search_and_generation(
    react: bool, layout: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from uuid import uuid4

    from tests.harness.test_react_loop import evidence

    context, restriction, request = "我问的是夜间器材借用", "只查2026版", "请解释办理条件"
    parts = [context, restriction, request] if layout == "front" else [context, request, restriction]
    if layout == "interleaved":
        parts = [request, context, "请说明归还要求", restriction]
    if react:
        parts.append("替我提交申请")
    entries = []
    for index, text in enumerate(parts):
        item = entry(text, source=f"s{index + 1}")
        if text in {context, restriction}:
            item.update(role="context" if text == context else "constraint", request_mode=None,
                        desired_result=None, confidence=None)
        elif text == "替我提交申请":
            item["desired_result"] = "state_change"
        entries.append(item)
    obj, _, answer, _ = assembled([intent(request)], answer="2026版要求登记器材。[1]",
        evidence=[evidence("c1", "2026版要求登记器材。", "租户借用说明")])
    obj._router = LlmRouter(llm_port=FakeLlm(complete_scripts=[LlmResponse(text=json.dumps(payload(entries), ensure_ascii=False))]),
        prompt_registry=build_default_registry(), prompt_version="v8")
    retriever = obj._react_loop._retriever if react or layout == "interleaved" else obj._fast_loop._retriever
    original = retriever.search_hits
    queries: list[str] = []

    async def search(**kwargs: Any) -> Any:
        queries.append(kwargs["query"])
        return await original(**kwargs)

    monkeypatch.setattr(retriever, "search_hits", search)
    events = [event async for event in obj.run(tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(),
        message="；".join(parts), permissions=frozenset({"campus.chat.use"}), persist=False)]
    assert queries and all(context in query and restriction in query
        and (request in query or "请说明归还要求" in query) for query in queries)
    assert all("替我提交申请" not in query for query in queries)
    assert answer.requests and all(context in str(r.messages) and restriction in str(r.messages) for r in answer.requests)
    assert all("替我提交申请" not in str(r.messages) for r in answer.requests)
    assert any(e.type.value == "citation" for e in events)


async def test_mixed_scope_context_and_unsupported_requests_do_not_reenter_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from uuid import uuid4

    from tests.harness.test_react_loop import evidence

    context, request, unsupported, excluded = "我问的是本校夜间器材借用", "请解释本校办理条件", "替我提交本校申请", "读取另一租户后台台账"
    context_entry = entry(context, role="context")
    context_entry.update(request_mode=None, desired_result=None, confidence=None)
    result, _ = await routed("；".join([context, request, unsupported, excluded]),
        [context_entry, entry(request, source="s2"), entry(unsupported, "state_change", source="s3")],
        scope="mixed", blocked_count=1, safe_fragments=[context, request, unsupported])
    assert not result.unavailable
    obj, _, answer, _ = assembled([intent(request)], answer="需要登记器材。[1]",
        evidence=[evidence("c1", "需要登记器材。")])
    normalized = obj._scope_route(result, safe_text="；".join([context, request, unsupported]), school_names=frozenset())
    normalized = obj._execution_route(normalized)
    assert normalized.route is not None and context in normalized.route.intents[0].args["query"]
    captured: list[str] = []
    original = obj._react_loop._retriever.search_hits

    async def search(**kwargs: Any) -> Any:
        captured.append(kwargs["query"])
        return await original(**kwargs)

    monkeypatch.setattr(obj._react_loop._retriever, "search_hits", search)
    obj._router = LlmRouter(llm_port=FakeLlm(complete_scripts=[LlmResponse(text=json.dumps(payload([
        context_entry, entry(request, source="s2"), entry(unsupported, "state_change", source="s3")],
        scope="mixed", blocked_count=1, safe_fragments=[context, request, unsupported]), ensure_ascii=False))]),
        prompt_registry=build_default_registry(), prompt_version="v8")
    events = [event async for event in obj.run(tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(),
        message="；".join([context, request, unsupported, excluded]),
        permissions=frozenset({"campus.chat.use"}), persist=False)]
    assert captured, [(e.type.value, e.payload.get("code"), e.payload.get("stop_reason")) for e in events]
    assert all(context in q and unsupported not in q and excluded not in q for q in captured)
    assert all(context in str(r.messages) and unsupported not in str(r.messages) and excluded not in str(r.messages) for r in answer.requests)
    assert any(e.type.value == "citation" for e in events)


async def test_untraceable_context_clarifies_instead_of_answering_without_it() -> None:
    context_entry = entry("原背景", role="context")
    context_entry.update(request_mode=None, desired_result=None, confidence=None)
    result, _ = await routed("原背景；解释条件", [context_entry, entry("解释条件", source="s2")])
    obj, _, _, _ = assembled([intent()])
    first = obj._scope_route(result, safe_text="原背景；解释条件", school_names=frozenset())
    normalized = obj._scope_route(first, safe_text="解释条件", school_names=frozenset())
    assert normalized.route is not None and normalized.route.intents[0].args["request_kind"] == "uncertain"
    assert normalized.semantic_entries[0].invalidated
    assert normalized.semantic_entries[1].invalidated
