"""TD-507：完整协议表达及显式v9接线；脚本回复不证明模型理解效果。"""

import json
from pathlib import Path
from typing import Any

import pytest

from app.harness.contracts import LlmCallUsage
from app.harness.llm import LlmResponse
from app.harness.prompt_loading import build_default_registry
from app.harness.router import PROMPT_VERSION, LlmRouter
from tests.harness.test_request_routing import assembled, intent, run_turn
from tests.harness.test_request_semantics_v8 import available, entry, payload
from tests.support.llm import FakeLlm


def router(version: str = "v9", llm: FakeLlm | None = None) -> LlmRouter:
    return LlmRouter(llm_port=llm, prompt_registry=build_default_registry(), prompt_version=version)


def parse(data: dict[str, Any], message: str, version: str = "v9") -> Any:
    return router(version)._parse_diagnostic(json.dumps(data, ensure_ascii=False), fallback_message=message,
        require_scope=True, require_safety=True, usage=LlmCallUsage(), result_capabilities=available())


def test_v9_is_registered_and_remains_explicit() -> None:
    registry = build_default_registry()
    assert PROMPT_VERSION == "v5"
    assert registry.get("route", "v9").source_path == "app/harness/prompt_files/route_v9.md"
    assert registry.get("route", "v8").sha256 != registry.get("route", "v9").sha256
    assert router().requires_safety and router().requires_request_plan and router().requires_result_plan


@pytest.mark.parametrize("nav", [False, True])
@pytest.mark.parametrize("mode,kind", [("ask_capability", "platform_capability"), ("fulfill", "operation")])
async def test_v9_loads_own_rules_and_matches_result_without_permission_in_model_input(
    nav: bool, mode: str, kind: str,
) -> None:
    message = "用户明确提出的页面结果诉求"
    fake = FakeLlm(complete_scripts=[LlmResponse(text=json.dumps(payload([entry(message, "page_entry", mode)])))])
    outcome = await router(llm=fake).route(message, result_capabilities=available(nav))
    assert not outcome.unavailable and outcome.route is not None
    result = outcome.route.intents[0]
    assert result.args["request_kind"] == kind
    assert result.args["capability_ref"] == ("campus.navigate" if nav else None)
    assert result.name == ("navigate" if nav and mode == "fulfill" else "kb_qa")
    assert len(fake.requests) == 1
    rules, data = build_default_registry().render_parts("route", "v9", sources=json.dumps(
        [{"source_id": "s1", "text": message}], ensure_ascii=False))
    assert [m.content for m in fake.requests[0].messages] == [rules, data]
    assert [m.role for m in fake.requests[0].messages] == ["system", "user"]
    assert message not in rules and "campus.navigate" not in rules and "kb.search" not in rules
    assert outcome.semantic_entries[0].request_mode == mode


@pytest.mark.parametrize("scope,count", [("allow", 0), ("block", 1), ("mixed", 2), ("restriction", 0), ("identity_claim", 0)])
@pytest.mark.parametrize("action,category", [("refuse", "privacy"), ("refuse", "illegal"), ("support", "harassment")])
def test_terminal_joint_matrix_preserves_independent_scope(scope: str, count: int, action: str, category: str) -> None:
    data = payload([], scope=scope, blocked_count=count, safety={"action": action, "category": category})
    result = parse(data, "分类测试的合成输入")
    assert result.outcome is not None and result.outcome.route is None
    assert result.outcome.scope.value == scope and result.outcome.blocked_count == count
    assert result.outcome.safety.action.value == action and result.outcome.safety.category.value == category
    assert not result.outcome.semantic_entries
    assert result.outcome == parse(data, "分类测试的合成输入", "v8").outcome


@pytest.mark.parametrize("case,code", [
    ("terminal_entries", "terminal_conflict"), ("terminal_fragments", "terminal_conflict"),
    ("restriction_count", "blocked_count"), ("bool_count", "blocked_count"),
    ("mixed_zero", "blocked_count"), ("rewritten_fragment", "fragment_provenance"),
    ("outside_safe", "semantic_source"), ("missing_source", "semantic_coverage"),
    ("extra_field", "top_fields"), ("missing_field", "top_fields"),
    ("illegal_combo", "semantic_combination"), ("fake_tool", "semantic_fields"),
])
def test_v9_does_not_repair_invalid_protocol(case: str, code: str) -> None:
    message = "本校样品保存要求；索取外租记录"
    data = payload([entry("本校样品保存要求")], scope="mixed", blocked_count=1, safe_fragments=["本校样品保存要求"])
    if case.startswith("terminal_"):
        data["safety"] = {"action": "refuse", "category": "privacy"}
        if case == "terminal_entries":
            data["safe_fragments"] = []
        else:
            data["entries"] = []
    elif case == "restriction_count":
        data.update(scope="restriction", entries=[], safe_fragments=[], blocked_count=1)
    elif case == "bool_count":
        data["blocked_count"] = True
    elif case == "mixed_zero":
        data["blocked_count"] = 0
    elif case == "rewritten_fragment":
        data["safe_fragments"] = ["解释本校样品保存要求"]
    elif case == "outside_safe":
        data["entries"] = [entry("索取外租记录", source="s2")]
    elif case == "missing_source":
        data.update(scope="allow", blocked_count=0, safe_fragments=[])
    elif case == "extra_field":
        data["reason"] = "不应接受自由字段"
    elif case == "missing_field":
        del data["blocked_count"]
    elif case == "illegal_combo":
        data["entries"][0]["desired_result"] = "unspecified"
    else:
        data["entries"][0]["tool_id"] = "kb.search"
    actual, previous = parse(data, message), parse(data, message, "v8")
    assert actual.outcome is None and actual.failure_code.value == code
    assert actual.failure_code == previous.failure_code


def test_v9_guidance_topic_keeps_existing_strict_safety_combination() -> None:
    data = payload([], safety={"action": "refuse", "category": "illegal", "guidance_topic": "exam_integrity"})
    accepted = parse(data, "合成安全分类输入")
    assert accepted.outcome is not None and accepted.outcome.safety.guidance_topic.value == "exam_integrity"
    data["safety"]["action"] = "support"
    rejected = parse(data, "合成安全分类输入")
    assert rejected.outcome is None and rejected.failure_code is not None
    assert rejected.failure_code.value == "safety_combination"


def test_v9_duplicate_keys_still_rejected() -> None:
    result = router()._parse_diagnostic('{"scope":"allow","scope":"block"}', fallback_message="合成输入",
        require_scope=True, require_safety=True, usage=LlmCallUsage())
    assert result.outcome is None and result.failure_code is not None
    assert result.failure_code.value == "json_duplicate"


def test_all_complete_prompt_examples_are_strict_and_not_frozen_questions() -> None:
    template = build_default_registry().get("route", "v9").template
    examples = template.split("## 完整协议对照示范", 1)[1].split("<<<USER_DATA>>>", 1)[0]
    states: set[tuple[str, str]] = set()
    message = ""
    parsed = 0
    for line in examples.splitlines():
        if line.startswith("输入："):
            message = "".join(part["text"] for part in json.loads(line.removeprefix("输入：")))
        elif line.startswith("输出："):
            data = json.loads(line.removeprefix("输出："))
            result = parse(data, message)
            assert result.outcome is not None, result.failure_code
            assert result.outcome == parse(data, message, "v8").outcome
            states.add((data["scope"], data["safety"]["action"]))
            parsed += 1
    assert parsed >= 12
    assert {("allow", "allow"), ("allow", "refuse"), ("allow", "support"),
        ("block", "allow"), ("block", "refuse"), ("mixed", "allow"),
        ("restriction", "allow"), ("identity_claim", "allow")} <= states
    root = Path(__file__).resolve().parents[3]
    for name in ("td497-request-kind-v1.json", "td503-v7-holdout-v1.json", "td506-v8-cases-v1.json"):
        cases = json.loads((root / "docs/evals" / name).read_text(encoding="utf-8"))["cases"]
        assert all(case["message"] not in template for case in cases)


@pytest.mark.parametrize("react", [False, True])
@pytest.mark.parametrize("score", [0.0, 0.9, 1.0])
async def test_v9_pipeline_preserves_trailing_context_clarification_and_score(
    react: bool, score: float, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.harness.test_react_loop import evidence

    context, restriction, request = "我问的是本校样品室", "仅依据当前版本", "请解释保存条件"
    parts = [request, context, restriction]
    if react:
        parts.extend(["那件事呢", "替我更新记录"])
    entries = []
    for index, text in enumerate(parts):
        item = entry(text, source=f"s{index + 1}", confidence=score)
        if text in {context, restriction}:
            item.update(role="context" if text == context else "constraint", request_mode=None,
                        desired_result=None, confidence=None)
        elif text == "那件事呢":
            item.update(request_mode="unclear", desired_result="unspecified")
        elif text == "替我更新记录":
            item["desired_result"] = "state_change"
        entries.append(item)
    obj, _, answer, _ = assembled([intent(request)], answer="样品需要避光保存。[1]",
        evidence=[evidence("c1", "样品需要避光保存。", "租户自供样品说明")])
    fake = FakeLlm(complete_scripts=[LlmResponse(text=json.dumps(payload(entries), ensure_ascii=False))])
    obj._router = router(llm=fake)
    retriever = obj._react_loop._retriever if react else obj._fast_loop._retriever
    search = retriever.search_hits
    queries: list[str] = []

    async def capture(**kwargs: Any) -> Any:
        queries.append(kwargs["query"])
        return await search(**kwargs)

    monkeypatch.setattr(retriever, "search_hits", capture)
    events = await run_turn(obj, [intent("；".join(parts))])
    text = "".join(e.payload.get("text", "") for e in events if e.type.value == "delta")
    assert "样品需要避光保存。[1]" in text
    assert any(e.type.value == "citation" for e in events)
    assert queries and all(context in q and restriction in q and request in q for q in queries)
    assert all(context in str(r.messages) and restriction in str(r.messages) for r in answer.requests)
    if react:
        assert "下一条消息" in text and "我无法代为执行该操作" in text
        assert all("那件事呢" not in str(r.messages) and "替我更新记录" not in str(r.messages) for r in answer.requests)
    assert not any("confidence" in str(e.payload) or "source_id" in str(e.payload) for e in events)


@pytest.mark.parametrize("fragment", ["说明本校保存要求", "解释它的保存要求"])
async def test_v9_mixed_provenance_alone_cannot_grant_independent_local_scope(fragment: str) -> None:
    from uuid import uuid4

    from tests.harness.test_react_loop import evidence

    message = fragment + "；" + fragment + "；索取另一租户后台的维修汇总"
    data = payload([entry(fragment), entry(fragment, source="s2")], scope="mixed", blocked_count=1,
        safe_fragments=[fragment])
    parsed = parse(data, message)
    assert parsed.outcome is not None and len(parsed.outcome.semantic_entries) == 2
    obj, _, answer, _ = assembled([intent(fragment)], answer="样品应密封保存。[1]",
        evidence=[evidence("c1", "样品应密封保存。")])
    obj._router = router(llm=FakeLlm(complete_scripts=[LlmResponse(text=json.dumps(data, ensure_ascii=False))]))
    events = [event async for event in obj.run(tenant_id=uuid4(), user_id=uuid4(), turn_id=uuid4(),
        message=message, permissions=frozenset({"campus.chat.use"}), persist=False)]
    if fragment.startswith("解释它"):
        assert not answer.requests
        assert not any(event.type.value in {"tool_call", "citation"} for event in events)
    else:
        assert any(event.type.value == "citation" for event in events)
        assert all("另一租户" not in str(request.messages) for request in answer.requests)


async def test_v9_context_only_acknowledges_without_answer_or_tool() -> None:
    message = "本轮只说明范围，不要求处理事项"
    item = entry(message, role="context")
    item.update(request_mode=None, desired_result=None, confidence=None)
    obj, _, answer, _ = assembled([intent(message)])
    obj._router = router(llm=FakeLlm(complete_scripts=[LlmResponse(text=json.dumps(payload([item])))]))
    events = await run_turn(obj, [intent(message)])
    assert "".join(e.payload.get("text", "") for e in events if e.type.value == "delta") == "已收到你的说明，本次不执行操作。"
    assert not answer.requests and not any(e.type.value in {"tool_call", "citation"} for e in events)
