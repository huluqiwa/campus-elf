"""TD-502：v7真实双租户知识链与澄清；脚本LLM不证明语义准确率。"""

import json
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.harness.chat_assembly import build_chat_loop
from app.harness.llm import LlmResponse, LlmStreamEvent
from app.harness.prompt_loading import build_default_registry
from app.harness.trace_db import DbTraceSink
from app.main import create_app
from tests.business.test_bs_m4_01_chat_fast_path import engines_available as engines_available
from tests.business.test_bs_m4_01_chat_fast_path import migrated_database as migrated_database
from tests.business.test_bs_m4_01_chat_fast_path import parse_sse
from tests.business.test_bs_m4_request_routing import DOCUMENTS, QUESTION, publish_document
from tests.business.test_bs_m4_request_routing import request_env as request_env
from tests.harness.test_request_routing import intent, payload
from tests.support.kb_env import KbEnv, login, rows
from tests.support.llm import FakeLlm

pytestmark = [pytest.mark.integration, pytest.mark.business]
UNCLEAR = "再把那个安排好"


async def chat_v7(school: str, items: list[Any], fact: str | None = None) -> tuple[list[Any], FakeLlm]:
    scripts = [LlmResponse(text=json.dumps(payload(items), ensure_ascii=False))]
    if len(items) > 1:
        scripts.append(LlmResponse(text="DONE"))
    fake = FakeLlm(complete_scripts=scripts, stream_scripts=[] if fact is None else [[
        LlmStreamEvent(kind="delta", text_delta=fact + "[1]"),
        LlmStreamEvent(kind="finish", finish_reason="stop"),
    ]])
    loop = build_chat_loop(get_settings(), trace_sink=DbTraceSink(), llm_port=fake, router_prompt_version="v7")
    async with AsyncClient(transport=ASGITransport(app=create_app(chat_loop=loop)), base_url="http://test") as client:
        result = await client.post("/api/v1/campus/chat/turns", headers=await login(client, "rk-reader", school),
            json={"message": "；".join(item.args["query"] for item in items)})
    assert result.status_code == 200
    return parse_sse(result.text), fake


@pytest.mark.timeout(240)
async def test_v7_real_documents_citations_clarification_and_storage(
    request_env: KbEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    published = [await publish_document(*doc, monkeypatch) for doc in DOCUMENTS]
    clarification = build_default_registry().render("request_clarification", "v1").strip()
    assert {t for t, _ in published} == {request_env.tenant_a, request_env.tenant_b}
    for index, (school, title, fact) in enumerate(DOCUMENTS):
        tenant, _ = published[index]
        other_title, other_fact = DOCUMENTS[1 - index][1:]
        events, fake = await chat_v7(school, [intent(QUESTION), intent(UNCLEAR, "uncertain")], fact)
        answer = "".join(data["text"] for name, data in events if name == "delta")
        assert fact + "[1]" in answer and clarification in answer
        citations = [data for name, data in events if name == "citation"]
        assert len(citations) == 1 and citations[0]["document"] == title
        assert citations[0]["index"] == 1
        assert other_title not in str(events) and other_fact not in str(fake.requests)
        assert len(fake.requests) == 3
        assert all(UNCLEAR not in str(r.messages) for r in fake.requests[1:])
        meta = next(data for name, data in events if name == "meta")
        stored = await rows("select content,status from conversation_messages where tenant_id=:t "
            "and trace_id=:trace and role='assistant'", t=str(tenant), trace=meta["trace_id"])
        assert stored == [{"content": answer, "status": "completed"}]
        traces = await rows("select route_path,stop_reason from chat_traces where tenant_id=:t and turn_id=:turn",
                            t=str(tenant), turn=meta["turn_id"])
        assert traces == [{"route_path": "react", "stop_reason": "FINAL_ANSWER"}]
        audits = await rows("select resource_id,result from audit_logs where tenant_id=:t "
            "and metadata_json->>'trace_id'=:trace and action='tool.execute'", t=str(tenant), trace=meta["trace_id"])
        assert audits and all(a == {"resource_id": "kb.search", "result": "success"} for a in audits)

        # 同一已发布资料存在时，纯不明确请求仍不得检索、生成或造引用。
        unclear_events, unclear_fake = await chat_v7(school, [intent(UNCLEAR, "uncertain")])
        assert "".join(d["text"] for n, d in unclear_events if n == "delta") == clarification
        assert len(unclear_fake.requests) == 1
        assert not any(n in {"tool_call", "citation"} for n, _ in unclear_events)
        unclear_meta = next(d for n, d in unclear_events if n == "meta")
        assert await rows("select resource_id from audit_logs where tenant_id=:t "
            "and metadata_json->>'trace_id'=:trace and action='tool.execute'",
            t=str(tenant), trace=unclear_meta["trace_id"]) == []
        assert await rows("select content,status from conversation_messages where tenant_id=:t "
            "and trace_id=:trace and role='assistant'", t=str(tenant), trace=unclear_meta["trace_id"]) == [
                {"content": clarification, "status": "completed"}]

        # 不支持的正常操作保持只读边界，不被换成澄清或承诺执行。
        operation_events, operation_fake = await chat_v7(school, [intent("替我发布观测记录", "operation")])
        operation_text = "".join(d["text"] for n, d in operation_events if n == "delta")
        assert operation_text == "我无法代为执行该操作。暂时没有这方面的信息。"
        assert len(operation_fake.requests) == 1
        assert not any(n in {"tool_call", "citation"} for n, _ in operation_events)

    from app.kb.chat_retrieval import ChatRetrievalError, ChatRetriever

    async def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise ChatRetrievalError("CHAT_SEARCH_FAILED")

    with monkeypatch.context() as fault:
        fault.setattr(ChatRetriever, "search_hits", unavailable)
        failed, failed_fake = await chat_v7(DOCUMENTS[0][0], [intent(QUESTION), intent(UNCLEAR, "uncertain")])
    fixed = "".join(d["text"] for n, d in failed if n == "delta")
    assert clarification in fixed and "暂时没有这方面的信息。" not in fixed
    assert failed[-1][0] == "error" and failed[-1][1]["code"] == "RETRIEVAL_FAILED"
    assert failed[-1][1]["partial"] is True
    assert not any(n in {"citation", "done"} for n, _ in failed)
    assert len(failed_fake.requests) == 2
    failed_meta = next(d for n, d in failed if n == "meta")
    assert await rows("select content,status from conversation_messages where tenant_id=:t "
        "and trace_id=:trace and role='assistant'", t=str(published[0][0]), trace=failed_meta["trace_id"]) == [
            {"content": fixed, "status": "partial"}]

    # 撤回当前文档对学生的权限后，问题仍明确：暂无资料，不应要求补充。
    tenant, version = published[0]
    author_id = (await rows("select id from users where tenant_id=:t and login_id='rk-author'",
                           t=str(tenant)))[0]["id"]
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as client:
        changed = await client.put(f"/api/v1/school/kb/document-versions/{version}/audiences",
            headers=await login(client, "rk-author", DOCUMENTS[0][0]),
            json={"audiences": [{"audience_type": "user", "audience_id": str(author_id)}]})
    assert changed.status_code == 200
    denied, denied_fake = await chat_v7(DOCUMENTS[0][0], [intent(QUESTION)])
    assert "".join(d["text"] for n, d in denied if n == "delta") == "暂时没有这方面的信息。"
    assert len(denied_fake.requests) == 1 and not any(n == "citation" for n, _ in denied)
    assert all(title not in str(denied) and fact not in str(denied) for _, title, fact in DOCUMENTS)
    assert next(d for n, d in denied if n == "tool_result")["hits"] == 0
