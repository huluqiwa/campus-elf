"""TD-501：固定首个拒绝原因，接受集合及安全执行边界不变。"""

import copy
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from app.harness.contracts import LlmCallUsage
from app.harness.llm import LlmError, LlmErrorCode, LlmResponse
from app.harness.prompt_loading import build_default_registry
from app.harness.router import LlmRouter, ProtocolFailure
from tests.harness.test_request_routing import assembled, intent, payload, run_turn, snapshot
from tests.support.llm import FakeLlm


def router(version: str = "v6") -> LlmRouter:
    return LlmRouter(llm_port=None, prompt_registry=build_default_registry(), prompt_version=version)


def test_prechange_acceptance_and_success_plans_are_unchanged() -> None:
    fixture = Path(__file__).parent / "fixtures/route_protocol_pre501.json"
    for case in json.loads(fixture.read_text(encoding="utf-8"))["cases"]:
        version = case["version"]
        result = router(version)._parse_diagnostic(
            case["text"], fallback_message="示例问题", require_scope=version not in {"v1", "v2"},
            require_safety=version in {"v4", "v5", "v6"}, usage=LlmCallUsage())
        actual = asdict(result.outcome) if result.outcome is not None else None
        if actual is not None:
            actual.pop("protocol_failure_code")
            assert actual.pop("clarify_uncertain") is False
            assert actual.pop("semantic_entries") == ()
            assert actual.pop("result_capabilities") == ()
            assert actual.pop("context_only") is False
            actual = json.loads(json.dumps(actual, default=lambda value: value.model_dump()))
        assert actual == case["expected"], case
        assert (result.failure_code is None) == (result.outcome is not None)


def parse(value: Any, version: str = "v6") -> Any:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return router(version)._parse_diagnostic(text, fallback_message="查一下本周公告",
        require_scope=version not in {"v1", "v2"}, require_safety=version in {"v4", "v5", "v6"},
        usage=LlmCallUsage(), capabilities=snapshot())


@pytest.mark.parametrize("field,value,code", [
    ("scope", 1, "scope_value"), ("scope", "bad", "scope_value"),
    ("safety", None, "safety_fields"),
    ("safety", {"action": [], "category": "none"}, "safety_value"),
    ("safety", {"action": "bad", "category": "none"}, "safety_value"),
    ("safety", {"action": "refuse", "category": "none"}, "safety_combination"),
    ("safety", {"action": "allow", "category": "none", "guidance_topic": "exam_integrity"}, "safety_combination"),
    ("safe_fragments", 7, "fragment_type"),
    ("safe_fragments", ["not-in-question"], "fragment_provenance"),
    ("blocked_count", True, "blocked_count"),
    ("intents", {}, "intents_type"), ("intents", [], "empty_intents"),
])
def test_top_level_rejections(field: str, value: Any, code: str) -> None:
    data = payload([intent()])
    data[field] = value
    result = parse(data)
    assert result.outcome is None and result.failure_code.value == code


@pytest.mark.parametrize("field,value,code", [
    ("name", "missing", "intent_name"), ("query", "", "intent_query"),
    ("query", "different-question", "intent_query_provenance"),
    ("confidence", True, "intent_confidence"), ("confidence", 2, "intent_confidence"),
    ("request_kind", "bad", "request_combination"),
    ("capability_ref", "kb.search", "request_combination"),
])
def test_intent_rejections(field: str, value: Any, code: str) -> None:
    data = payload([intent()])
    data["intents"][0][field] = value
    result = parse(data)
    assert result.outcome is None and result.failure_code.value == code


@pytest.mark.parametrize("text,code", [
    ("not json", "json_missing"), ('{"x":}', "json_invalid"),
    ('{"secret-key":"private","secret-key":"private"}', "json_duplicate"),
    ('{"intents":[]}', "scope_value"),
])
def test_json_failure_never_contains_input(text: str, code: str) -> None:
    result = parse(text)
    assert result.failure_code.value == code
    assert "private" not in repr(result) and "secret-key" not in repr(result)


def test_first_failure_and_fields_completeness() -> None:
    data = payload([intent()])
    data["extra"] = "private"
    data["intents"][0]["request_kind"] = "bad"
    assert parse(data).failure_code is ProtocolFailure.TOP_FIELDS
    data.pop("extra")
    data["intents"][0].pop("capability_ref")
    assert parse(data).failure_code is ProtocolFailure.INTENT_FIELDS


def test_defensive_root_type_without_changing_json_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    # 既有抽取正则只匹配大括号；此防御出口用局部替身覆盖，不能为可测性放宽抽取。
    monkeypatch.setattr(json, "loads", lambda *args, **kwargs: [])
    assert parse("{}").failure_code is ProtocolFailure.ROOT_TYPE


@pytest.mark.parametrize("mutation,code", [
    ("safety_extra", "safety_fields"), ("topic_type", "safety_value"),
    ("topic_unknown", "safety_value"), ("fragment_empty", "fragment_provenance"),
    ("fragment_nonstring", "fragment_provenance"), ("intent_nondict", "intent_fields"),
    ("terminal_fragment", "terminal_conflict"), ("legacy_extra", "top_fields"),
    ("legacy_intent_extra", "intent_fields"),
])
def test_remaining_rejection_exits(mutation: str, code: str) -> None:
    data = payload([intent()])
    version = "v6"
    if mutation == "safety_extra":
        data["safety"]["extra"] = True
    elif mutation.startswith("topic"):
        data["safety"]["guidance_topic"] = [] if mutation == "topic_type" else "bad"
    elif mutation.startswith("fragment"):
        data["safe_fragments"] = ["" if mutation == "fragment_empty" else 1]
    elif mutation == "intent_nondict":
        data["intents"] = [False]
    elif mutation == "terminal_fragment":
        data.update(scope="block", blocked_count=1, intents=[], safe_fragments=["公告"])
    else:
        version = "v1"
        data = {"intents": [{"name": "kb_qa", "query": "公告"}]}
        if mutation == "legacy_extra":
            data["extra"] = True
        else:
            data["intents"][0]["extra"] = True
    assert parse(data, version).failure_code.value == code


def test_mixed_and_terminal_conflicts() -> None:
    data = payload([intent()])
    data.update(scope="block", blocked_count=1)
    assert parse(data).failure_code is ProtocolFailure.TERMINAL_CONFLICT
    data.update(scope="mixed")
    assert parse(data).failure_code is ProtocolFailure.MIXED_FRAGMENTS
    data["safe_fragments"] = ["公告"]
    assert parse(data).failure_code is ProtocolFailure.MIXED_QUERY_PROVENANCE
    data.update(scope="allow", blocked_count=0)
    assert parse(data).failure_code is ProtocolFailure.MIXED_FRAGMENTS


@pytest.mark.parametrize("version", ["v1", "v2", "v3", "v4", "v5", "v6"])
def test_legacy_wrapper_and_diagnostic_return_identical_plans(version: str) -> None:
    data = payload([intent()])
    if version != "v6":
        for item in data["intents"]:
            del item["request_kind"], item["capability_ref"]
    if version not in {"v4", "v5", "v6"}:
        data.pop("safety")
    if version in {"v1", "v2"}:
        data = {"intents": data["intents"]}
    obj = router(version)
    kwargs: dict[str, Any] = dict(fallback_message="查一下本周公告", require_scope=version not in {"v1", "v2"},
                  require_safety=version in {"v4", "v5", "v6"}, usage=LlmCallUsage(),
                  capabilities=snapshot())
    raw = json.dumps(data, ensure_ascii=False)
    assert obj._parse(raw, **kwargs) == obj._parse_diagnostic(raw, **kwargs).outcome
    assert parse(data, version).failure_code is None


async def test_invalid_plan_still_stops_before_tools_and_generation() -> None:
    items = [intent()]
    items[0].args["request_kind"] = "bad"
    obj, _, answer, _ = assembled(items)
    events = await run_turn(obj, items)
    assert not answer.requests and not any(e.type.value == "tool_call" for e in events)
    assert events[-1].payload["stop_reason"] == "GUARD_BLOCK"
    serialized = json.dumps([e.payload for e in events], ensure_ascii=False, default=str)
    assert "protocol_failure_code" not in serialized and "request_combination" not in serialized


async def test_call_failure_is_not_a_protocol_failure() -> None:
    fake = FakeLlm(complete_scripts=[LlmError(LlmErrorCode.TIMEOUT)])
    outcome = await LlmRouter(llm_port=fake, prompt_registry=build_default_registry(),
                              prompt_version="v6").route("查一下本周公告", capabilities=snapshot())
    assert outcome.protocol_failure_code is None and outcome.unavailable
    assert len(fake.requests) == 1


async def test_route_failure_code_and_success_clear_code() -> None:
    good = payload([intent()])
    bad = copy.deepcopy(good)
    bad["intents"][0]["capability_ref"] = "kb.search"
    fake = FakeLlm(complete_scripts=[LlmResponse(text=json.dumps(bad)), LlmResponse(text=json.dumps(good))])
    obj = LlmRouter(llm_port=fake, prompt_registry=build_default_registry(), prompt_version="v6")
    rejected = await obj.route("查一下本周公告", capabilities=snapshot())
    accepted = await obj.route("查一下本周公告", capabilities=snapshot())
    assert rejected.protocol_failure_code is ProtocolFailure.REQUEST_COMBINATION
    assert rejected.unavailable and rejected.safety_unavailable
    assert accepted.protocol_failure_code is None and not accepted.unavailable
