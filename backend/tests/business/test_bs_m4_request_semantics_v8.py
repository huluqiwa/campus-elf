"""TD-504: real two-tenant KB execution with scripted v8, never claims model accuracy."""

import json
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.harness.chat_assembly import build_chat_loop
from app.harness.llm import LlmResponse, LlmStreamEvent
from app.harness.semantic_requests import split_sources
from app.harness.trace_db import DbTraceSink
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
UNCLEAR = "那项请再处理"


async def chat_v8(school: str, parts: list[tuple[str, str, str]], fact: str | None = None,
                  context: tuple[str, ...] = (), context_after: bool = False) -> tuple[list[Any], FakeLlm]:
    texts = [part[0] for part in parts]
    message = "；".join([*texts, *context] if context_after else [*context, *texts])
    sources = split_sources(message)
    entries = []
    for index, text in enumerate(context):
        item = entry(text, source=sources[index + len(parts) if context_after else index].id,
                     role="context" if index == 0 else "constraint")
        item.update(request_mode=None, desired_result=None, confidence=None)
        entries.append(item)
    entries.extend(entry(query, result, mode, source.id)
        for (query, mode, result), source in zip(parts, sources[:len(parts)] if context_after else sources[len(context):], strict=True))
    completes = [LlmResponse(text=json.dumps(payload(entries), ensure_ascii=False))]
    if len(parts) > 1:
        completes.append(LlmResponse(text="DONE"))
    fake = FakeLlm(complete_scripts=completes, stream_scripts=[] if fact is None else [[
        LlmStreamEvent(kind="delta", text_delta=fact + "[1]"),
        LlmStreamEvent(kind="finish", finish_reason="stop")]])
    loop = build_chat_loop(get_settings(), llm_port=fake, trace_sink=DbTraceSink(), router_prompt_version="v8")
    async with AsyncClient(transport=ASGITransport(app=create_app(chat_loop=loop)), base_url="http://test") as client:
        response = await client.post("/api/v1/campus/chat/turns", headers=await login(client, "rk-reader", school),
            json={"message": message})
    assert response.status_code == 200
    return parse_sse(response.text), fake


@pytest.mark.timeout(240)
async def test_v8_real_kb_semantics_citations_acl_partial_and_audit(request_env: KbEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.harness.prompt_loading import build_default_registry

    published = [await publish_document(*doc, monkeypatch) for doc in DOCUMENTS]
    assert {t for t, _ in published} == {request_env.tenant_a, request_env.tenant_b}
    clarify = build_default_registry().render("request_clarification", "v1").strip()
    for index, (school, title, fact) in enumerate(DOCUMENTS):
        tenant, _ = published[index]
        events, fake = await chat_v8(school, [(QUESTION, "fulfill", "document_content"),
            (UNCLEAR, "unclear", "unspecified"), ("替我修改观测记录", "fulfill", "state_change")], fact)
        answer = "".join(d["text"] for n, d in events if n == "delta")
        assert fact + "[1]" in answer and clarify in answer and "我无法代为执行该操作" in answer
        citations = [d for n, d in events if n == "citation"]
        assert len(citations) == 1 and citations[0]["document"] == title and citations[0]["index"] == 1
        assert DOCUMENTS[1-index][1] not in str(events) and DOCUMENTS[1-index][2] not in str(fake.requests)
        assert len(fake.requests) == 3
        assert all(UNCLEAR not in str(r.messages) and "替我修改观测记录" not in str(r.messages) for r in fake.requests[1:])
        assert "campus.navigate" not in str(fake.requests[0].messages)
        meta = next(d for n, d in events if n == "meta")
        assert await rows("select content,status from conversation_messages where tenant_id=:t and trace_id=:tr and role='assistant'",
            t=str(tenant), tr=meta["trace_id"]) == [{"content": answer, "status": "completed"}]
        assert await rows("select stop_reason,route_path from chat_traces where tenant_id=:t and turn_id=:turn",
            t=str(tenant), turn=meta["turn_id"]) == [{"stop_reason": "FINAL_ANSWER", "route_path": "react"}]
        audits = await rows("select resource_id,result from audit_logs where tenant_id=:t and metadata_json->>'trace_id'=:tr "
            "and action='tool.execute'", t=str(tenant), tr=meta["trace_id"])
        assert audits and all(r == {"resource_id": "kb.search", "result": "success"} for r in audits)
        fixed, fixed_fake = await chat_v8(school, [("处理那一项", "unclear", "unspecified")])
        assert "".join(d["text"] for n, d in fixed if n == "delta") == clarify
        assert len(fixed_fake.requests) == 1 and not any(n in {"citation", "tool_call"} for n, _ in fixed)
        unsupported, unsupported_fake = await chat_v8(school, [("把这段声音转成文字", "fulfill", "other_clear_result")])
        assert "".join(d["text"] for n, d in unsupported if n == "delta") == "暂时没有这方面的信息。"
        assert len(unsupported_fake.requests) == 1 and not any(n == "tool_call" for n, _ in unsupported)

    # The actual retriever and answer input must retain same-turn context on both paths.
    from app.kb.chat_retrieval import ChatRetriever

    requested_context = ("我问的是本周观测活动", "只依据已发布通知")
    queries: list[str] = []
    original_search = ChatRetriever.search_hits

    async def capture(self: ChatRetriever, **kwargs: Any) -> Any:
        queries.append(kwargs["query"])
        return await original_search(self, **kwargs)

    with monkeypatch.context() as capture_patch:
        capture_patch.setattr(ChatRetriever, "search_hits", capture)
        for mixed in (False, True):
            parts = [("请解释安排", "fulfill", "document_content")]
            if mixed:
                parts.append((UNCLEAR, "unclear", "unspecified"))
            events, fake = await chat_v8(DOCUMENTS[0][0], parts, DOCUMENTS[0][2],
                context=requested_context, context_after=True)
            assert any(n == "citation" and d["document"] == DOCUMENTS[0][1] for n, d in events)
            assert all(all(text in str(r.messages) for text in requested_context) for r in fake.requests[1:])
    assert queries and all(all(text in q for text in requested_context) and "请解释安排" in q for q in queries)

    from app.kb.chat_retrieval import ChatRetrievalError, ChatRetriever

    async def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise ChatRetrievalError("CHAT_SEARCH_FAILED")

    with monkeypatch.context() as fault:
        fault.setattr(ChatRetriever, "search_hits", unavailable)
        events, fake = await chat_v8(DOCUMENTS[0][0], [(QUESTION, "fulfill", "document_content"), (UNCLEAR, "unclear", "unspecified")])
    text = "".join(d["text"] for n, d in events if n == "delta")
    assert clarify in text and len(fake.requests) == 2
    assert events[-1][0] == "error" and events[-1][1]["code"] == "RETRIEVAL_FAILED" and events[-1][1]["partial"]
    assert not any(n in {"done", "citation"} for n, _ in events)
    meta = next(d for n, d in events if n == "meta")
    assert await rows("select content,status from conversation_messages where tenant_id=:t and trace_id=:tr and role='assistant'",
        t=str(published[0][0]), tr=meta["trace_id"]) == [{"content": text, "status": "partial"}]

    tenant, version = published[0]
    author = (await rows("select id from users where tenant_id=:t and login_id='rk-author'", t=str(tenant)))[0]["id"]
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as client:
        changed = await client.put(f"/api/v1/school/kb/document-versions/{version}/audiences",
            headers=await login(client, "rk-author", DOCUMENTS[0][0]),
            json={"audiences": [{"audience_type": "user", "audience_id": str(author)}]})
    assert changed.status_code == 200
    denied, fake = await chat_v8(DOCUMENTS[0][0], [(QUESTION, "fulfill", "document_content")])
    assert "".join(d["text"] for n, d in denied if n == "delta") == "暂时没有这方面的信息。"
    assert len(fake.requests) == 1 and not any(n == "citation" for n, _ in denied)
    assert next(d for n, d in denied if n == "tool_result")["hits"] == 0
    assert all(title not in str(denied) and fact not in str(denied) for _, title, fact in DOCUMENTS)
