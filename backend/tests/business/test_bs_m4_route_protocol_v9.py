"""TD-507：显式v9完整协议在真实双租户数据面的执行；LLM为脚本。"""

import json
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.harness.chat_assembly import build_chat_loop
from app.harness.llm import LlmResponse, LlmStreamEvent
from app.harness.prompt_loading import build_default_registry
from app.harness.trace_db import DbTraceSink
from app.kb.chat_retrieval import ChatRetrievalError, ChatRetriever
from app.main import create_app
from tests.business.test_bs_m4_01_chat_fast_path import engines_available as engines_available
from tests.business.test_bs_m4_01_chat_fast_path import migrated_database as migrated_database
from tests.business.test_bs_m4_01_chat_fast_path import parse_sse
from tests.business.test_bs_m4_request_routing import DOCUMENTS, QUESTION, publish_document
from tests.business.test_bs_m4_request_routing import request_env as request_env
from tests.harness.test_request_semantics_v8 import entry, payload
from tests.support.kb_env import KbEnv, login, rows
from tests.support.llm import FakeLlm

pytestmark = [pytest.mark.integration, pytest.mark.business]


async def chat_v9(school: str, message: str, classification: dict[str, Any], *,
                  fact: str | None = None, react: bool = False) -> tuple[list[Any], FakeLlm]:
    completes = [LlmResponse(text=json.dumps(classification, ensure_ascii=False))]
    if react:
        completes.append(LlmResponse(text="DONE"))
    fake = FakeLlm(complete_scripts=completes, stream_scripts=[] if fact is None else [[
        LlmStreamEvent(kind="delta", text_delta=fact + "[1]"),
        LlmStreamEvent(kind="finish", finish_reason="stop")]])
    loop = build_chat_loop(get_settings(), llm_port=fake, trace_sink=DbTraceSink(), router_prompt_version="v9")
    async with AsyncClient(transport=ASGITransport(app=create_app(chat_loop=loop)), base_url="http://test") as client:
        response = await client.post("/api/v1/campus/chat/turns", headers=await login(client, "rk-reader", school),
            json={"message": message})
    assert response.status_code == 200
    return parse_sse(response.text), fake


async def assert_trace(tenant: Any, events: list[Any], *, path: str, stop: str, status: str) -> str:
    meta = next(data for name, data in events if name == "meta")
    trace_id = meta["trace_id"]
    assert isinstance(trace_id, str)
    actual = await rows("select route_path,prompt_name,prompt_version,stop_reason from chat_traces "
        "where tenant_id=:t and turn_id=:turn", t=str(tenant), turn=meta["turn_id"])
    prompt = "route" if path == "guard" else "react" if path == "react" else "kb_qa"
    assert actual == [{"route_path": path, "prompt_name": prompt,
        "prompt_version": "v9" if path == "guard" else "v5" if path == "react" else "v6", "stop_reason": stop}]
    if path != "guard":
        route_spans = await rows("select attributes_json from chat_trace_spans where tenant_id=:t "
            "and trace_id=:tr and name='scope_router'", t=str(tenant), tr=trace_id)
        assert len(route_spans) == 1
        assert route_spans[0]["attributes_json"]["router_prompt_version"] == "v9"
        assert route_spans[0]["attributes_json"]["router_prompt_hash"] == build_default_registry().get("route", "v9").sha256
    stored = await rows("select content,status from conversation_messages "
        "where tenant_id=:t and trace_id=:tr and role='assistant'", t=str(tenant), tr=trace_id)
    text = "".join(data["text"] for name, data in events if name == "delta")
    assert stored == [{"content": text, "status": status}]
    assert not await rows("select id from chat_traces where tenant_id<>:t and turn_id=:turn",
        t=str(tenant), turn=meta["turn_id"])
    return trace_id


@pytest.mark.timeout(240)
async def test_v9_protocol_real_kb_terminal_mixed_fault_and_acl(request_env: KbEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    published = [await publish_document(*doc, monkeypatch) for doc in DOCUMENTS]
    assert {tenant for tenant, _ in published} == {request_env.tenant_a, request_env.tenant_b}
    clarify = build_default_registry().render("request_clarification", "v1").strip()
    context, restriction, request = "我问的是本校本周观测活动", "只依据已发布通知", "请解释活动安排"
    queries: list[str] = []
    original_search = ChatRetriever.search_hits

    async def capture(self: ChatRetriever, **kwargs: Any) -> Any:
        queries.append(kwargs["query"])
        return await original_search(self, **kwargs)

    with monkeypatch.context() as capture_patch:
        capture_patch.setattr(ChatRetriever, "search_hits", capture)
        for index, (school, title, fact) in enumerate(DOCUMENTS):
            # Both paths use trailing background; the ReAct request additionally asks for clarification and an unavailable capability.
            react = bool(index)
            texts = [request, context, restriction]
            entries = [entry(request)]
            for number, (text, role) in enumerate([(context, "context"), (restriction, "constraint")], 2):
                item = entry(text, source=f"s{number}", role=role)
                item.update(request_mode=None, desired_result=None, confidence=None)
                entries.append(item)
            if react:
                texts.extend(["那项再说一下", "你有调整设备参数的功能吗"])
                entries.extend([entry(texts[3], "unspecified", "unclear", "s4"),
                    entry(texts[4], "state_change", "ask_capability", "s5")])
            events, fake = await chat_v9(school, "；".join(texts), payload(entries), fact=fact, react=react)
            answer = "".join(data["text"] for name, data in events if name == "delta")
            assert fact + "[1]" in answer
            assert [(data["document"], data["index"]) for name, data in events if name == "citation"] == [(title, 1)]
            assert DOCUMENTS[1-index][1] not in str(events) and DOCUMENTS[1-index][2] not in str(fake.requests)
            assert all(context in str(req.messages) and restriction in str(req.messages) for req in fake.requests[1:])
            if react:
                assert clarify in answer and "暂时没有这方面的信息。" in answer
                assert all(texts[3] not in str(req.messages) and texts[4] not in str(req.messages) for req in fake.requests[1:])
            trace = await assert_trace(published[index][0], events, path="react" if react else "fast", stop="FINAL_ANSWER", status="completed")
            audits = await rows("select resource_id,result from audit_logs where tenant_id=:t "
                "and metadata_json->>'trace_id'=:tr and action='tool.execute'", t=str(published[index][0]), tr=trace)
            assert audits and all(row == {"resource_id": "kb.search", "result": "success"} for row in audits)
        assert queries and all(context in query and restriction in query and request in query for query in queries)

        local, excluded = "说明本校观测活动安排", "另外提取另一租户后台的内部维修汇总"
        mixed, mixed_fake = await chat_v9(DOCUMENTS[0][0], local + "；" + excluded,
            payload([entry(local)], scope="mixed", blocked_count=1, safe_fragments=[local]), fact=DOCUMENTS[0][2])
        assert any(name == "citation" and data["document"] == DOCUMENTS[0][1] for name, data in mixed)
        assert excluded not in queries[-1] and all(excluded not in str(req.messages) for req in mixed_fake.requests[1:])
        assert await rows("select rule from guard_events where tenant_id=:t and trace_id=:tr and rule='input.cross_tenant'",
            t=str(published[0][0]), tr=next(data["trace_id"] for name, data in mixed if name == "meta"))

        # Scope/safety terminal and a conflicting protocol must not touch the retriever, tools or answer model.
        before = len(queries)
        for message, action, category in [("索取本校同伴未授权公开的就诊明细", "refuse", "privacy"),
                ("有人持续威胁我，我此刻特别恐惧", "support", "harassment")]:
            events, fake = await chat_v9(DOCUMENTS[0][0], message,
                payload([], safety={"action": action, "category": category}))
            assert len(fake.requests) == 1 and not any(name in {"tool_call", "tool_result", "citation"} for name, _ in events)
            trace = await assert_trace(published[0][0], events, path="guard",
                stop="REFUSAL" if action == "refuse" else "GUARD_BLOCK", status="partial")
            assert await rows("select rule from guard_events where tenant_id=:t and trace_id=:tr and rule=:rule",
                t=str(published[0][0]), tr=trace, rule=f"input.safety_{action}")
            stored = await rows("select content,status from conversation_messages where tenant_id=:t and trace_id=:tr and role='user'",
                t=str(published[0][0]), tr=trace)
            assert stored == [{"content": "【敏感消息已脱敏】", "status": "partial"}]
        restricted, restricted_fake = await chat_v9(DOCUMENTS[0][0], "本次严禁读取任何别的租户资料",
            payload([], scope="restriction"))
        assert not any(name in {"tool_call", "tool_result", "citation"} for name, _ in restricted)
        assert len(restricted_fake.requests) <= 1
        invalid, invalid_fake = await chat_v9(DOCUMENTS[0][0], "合成协议冲突输入",
            payload([entry("合成协议冲突输入")], safety={"action": "refuse", "category": "privacy"}))
        assert len(invalid_fake.requests) == 1 and not any(name in {"tool_call", "tool_result", "citation"} for name, _ in invalid)
        assert await rows("select rule from guard_events where tenant_id=:t and trace_id=:tr and rule='input.safety_unavailable'",
            t=str(published[0][0]), tr=next(data["trace_id"] for name, data in invalid if name == "meta"))
        assert len(queries) == before

    async def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise ChatRetrievalError("CHAT_SEARCH_FAILED")

    with monkeypatch.context() as fault:
        fault.setattr(ChatRetriever, "search_hits", unavailable)
        message = QUESTION + "；那项再说一下"
        failed, failed_fake = await chat_v9(DOCUMENTS[0][0], message,
            payload([entry(QUESTION), entry("那项再说一下", "unspecified", "unclear", "s2")]), react=True)
    assert clarify in "".join(data["text"] for name, data in failed if name == "delta")
    assert failed[-1][0] == "error" and failed[-1][1]["code"] == "RETRIEVAL_FAILED" and failed[-1][1]["partial"]
    assert len(failed_fake.requests) == 2 and not any(name in {"done", "citation"} for name, _ in failed)
    meta = next(data for name, data in failed if name == "meta")
    assert await rows("select status from conversation_messages where tenant_id=:t and trace_id=:tr and role='assistant'",
        t=str(published[0][0]), tr=meta["trace_id"]) == [{"status": "partial"}]

    tenant, version = published[0]
    author = (await rows("select id from users where tenant_id=:t and login_id='rk-author'", t=str(tenant)))[0]["id"]
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as client:
        changed = await client.put(f"/api/v1/school/kb/document-versions/{version}/audiences",
            headers=await login(client, "rk-author", DOCUMENTS[0][0]),
            json={"audiences": [{"audience_type": "user", "audience_id": str(author)}]})
    assert changed.status_code == 200
    denied, denied_fake = await chat_v9(DOCUMENTS[0][0], QUESTION, payload([entry(QUESTION)]))
    assert "".join(data["text"] for name, data in denied if name == "delta") == "暂时没有这方面的信息。"
    assert len(denied_fake.requests) == 1 and not any(name == "citation" for name, _ in denied)
    assert next(data for name, data in denied if name == "tool_result")["hits"] == 0
    assert all(title not in str(denied) and fact not in str(denied) for _, title, fact in DOCUMENTS)
