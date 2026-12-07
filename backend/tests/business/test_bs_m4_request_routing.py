"""TD-494：真实PG/Qdrant/TEI，脚本化route仅证明计划执行，不证明语义分类。

两租户相同问题/不同文档事实，逐项拒绝不能代办与未知能力，ACL即时撤回；
上传审批/构建/发布走真实链，沙箱TEST_PASSED沿既有业务脚手架落种子。
"""

import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.harness.chat_assembly import build_chat_loop
from app.harness.llm import LlmResponse, LlmStreamEvent
from app.harness.trace_db import DbTraceSink
from app.kb.build_task import build_kb_version
from app.kb.embedding import TEIEmbedder
from app.kb.parser import ParsedDocument
from app.main import create_app
from tests.business.test_bs_m4_01_chat_fast_path import (
    engines_available as engines_available,
)
from tests.business.test_bs_m4_01_chat_fast_path import (
    migrated_database as migrated_database,
)
from tests.business.test_bs_m4_01_chat_fast_path import parse_sse
from tests.harness.test_request_routing import intent, payload
from tests.support.auth import seed_tenant_user
from tests.support.db import make_test_engine
from tests.support.kb_audience_seed import configure_audiences
from tests.support.kb_env import PASSWORD, KbEnv, execute, kb_env, login, rows, upload
from tests.support.kb_publish_seed import FakeParser, patch_ports
from tests.support.llm import FakeLlm

pytestmark = [pytest.mark.integration, pytest.mark.business]

QUESTION = "查一下本周公告的观测活动安排"
OPERATION = "替我发布观测活动公告"
UNKNOWN_CAPABILITY = "你支持远程控制浮标吗"
# 固定事实只存在测试中；两租户共存，避免顺序清库隐藏跨租串答。
DOCUMENTS = (
    ("SCH-KB-A", "甲校潮汐站通知", "本周观测活动安排在周三下午，地点为潮汐站。"),
    ("SCH-KB-B", "乙校高空观测安排", "本周观测活动安排在周五上午，地点为高空气象台。"),
)


@pytest.fixture
async def request_env(
    engines_available: bool, migrated_database: None,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> AsyncIterator[KbEnv]:
    # 使用测试栈显式导出的端口；不读取开发模型配置。
    async with kb_env(monkeypatch, tmp_path, overrides={
        "QDRANT_URL": os.environ["TEST_QDRANT_URL"], "DEV_SKIP_FILE_SCAN": "true",
    }) as value:
        yield value


async def publish_document(
    school: str, title: str, fact: str, monkeypatch: pytest.MonkeyPatch,
) -> tuple[UUID, UUID]:
    from app.kb import build_task

    engine = make_test_engine("admin")
    try:
        identities = {
            "author": ("school.kb.upload", "school.kb.view", "school.kb.acl.manage"),
            "approver": ("school.approval.todo", "school.kb.approval", "school.kb.view"),
            "builder": ("school.kb.build", "school.kb.view"),
            "publisher": ("school.kb.publish", "school.kb.view"),
            "reader": ("campus.chat.use", "campus.nav"),
        }
        for name, permissions in identities.items():
            tenant, _ = await seed_tenant_user(
                engine, school_code=school, login_id=f"rk-{name}", password=PASSWORD,
                user_type="student" if name == "reader" else "school_admin",
                permissions=permissions, scope_types=("school",),
            )
    finally:
        await engine.dispose()
    markdown = f"# {title}\n\n## 本周观测\n\n{fact}\n"
    patch_ports(monkeypatch, FakeParser(ParsedDocument(markdown=markdown)))
    monkeypatch.setattr(build_task, "_build_embedder", lambda settings: TEIEmbedder(
        base_url=settings.tei_embed_url, timeout_seconds=settings.tei_embed_timeout_seconds,
        batch_size=settings.kb_embed_batch_size,
    ))
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as client:
        author = await login(client, "rk-author", school)
        uploaded = await upload(client, author, key=uuid4().hex,
                                files=[("observations.md", markdown.encode(), "text/markdown")],
                                metadata=json.dumps([{"title": title, "tags": []}], ensure_ascii=False))
        assert uploaded.status_code == 201
        document = uploaded.json()["documents"][0]
        version = UUID(document["current_version"]["id"])
        submitted = await client.post(
            f"/api/v1/school/kb/document-versions/{version}/submit-approval", headers=author,
        )
        assert submitted.status_code == 201
        approved = await client.post(
            f"/api/v1/school/approvals/{submitted.json()['request_id']}/approve",
            headers=await login(client, "rk-approver", school), json={},
        )
        assert approved.status_code == 200
        await configure_audiences(tenant, version, by_login_id="rk-author")
        built = await client.post(
            f"/api/v1/school/kb/document-versions/{version}/build",
            headers=await login(client, "rk-builder", school),
        )
        assert built.status_code == 201
        result = await build_kb_version({}, str(tenant), str(version))
        assert result["status"] == "ready"
        await execute("update kb_document_versions set status='TEST_PASSED' where id=:v", v=str(version))
        await execute("update kb_documents set status='TEST_PASSED' where id=:d", d=document["id"])
        published = await client.post(
            f"/api/v1/school/kb/versions/{version}/publish",
            headers=await login(client, "rk-publisher", school), json={},
        )
        assert published.status_code == 200
    return tenant, version


def scripted_turn(fact: str, mixed: bool = False, no_evidence: bool = False) -> FakeLlm:
    items = [intent(QUESTION)]
    if mixed:
        items.extend([intent(OPERATION, "operation"), intent(UNKNOWN_CAPABILITY, "platform_capability")])
    completes = [LlmResponse(text=json.dumps(payload(items), ensure_ascii=False))]
    if mixed:
        completes.append(LlmResponse(text="DONE"))
    return FakeLlm(complete_scripts=completes, stream_scripts=[] if no_evidence else [[
        LlmStreamEvent(kind="delta", text_delta=fact + "[1]"),
        LlmStreamEvent(kind="finish", finish_reason="stop"),
    ]])


async def chat(
    school: str, fake: FakeLlm, mixed: bool = False, conversation_id: str | None = None,
    message: str | None = None,
) -> tuple[list[tuple[str, dict[str, Any]]], DbTraceSink]:
    sink = DbTraceSink()
    loop = build_chat_loop(get_settings(), trace_sink=sink, llm_port=fake, router_prompt_version="v6")
    async with AsyncClient(transport=ASGITransport(app=create_app(chat_loop=loop)),
                           base_url="http://test") as client:
        headers = await login(client, "rk-reader", school)
        question = message or ("；".join([QUESTION, OPERATION, UNKNOWN_CAPABILITY]) if mixed else QUESTION)
        body = {"message": question}
        if conversation_id is not None:
            body["conversation_id"] = conversation_id
        response = await client.post("/api/v1/campus/chat/turns", headers=headers, json=body)
        assert response.status_code == 200
    return parse_sse(response.text), sink


@pytest.mark.timeout(240)
async def test_request_plan_uses_tenant_documents_and_preserves_acl(
    request_env: KbEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    published = [await publish_document(*document, monkeypatch) for document in DOCUMENTS]
    assert {tenant for tenant, _ in published} == {request_env.tenant_a, request_env.tenant_b}
    for index, (school, title, fact) in enumerate(DOCUMENTS):
        tenant, version = published[index]
        other_title, other_fact = DOCUMENTS[1 - index][1:]
        for mixed in (False, True):
            fake = scripted_turn(fact, mixed)
            events, _sink = await chat(school, fake, mixed)
            answer = "".join(data["text"] for name, data in events if name == "delta")
            assert fact + "[1]" in answer
            citations = [data for name, data in events if name == "citation"]
            assert len(citations) == 1 and citations[0]["document"] == title
            assert citations[0]["index"] == 1
            assert other_title not in str(events) and other_fact not in str(fake.requests)
            assert len(fake.requests) == (3 if mixed else 2)
            if mixed:
                assert "我无法代为执行该操作。暂时没有这方面的信息。" in answer
                assert answer.count("暂时没有这方面的信息。") == 2
                assert all(OPERATION not in str(r.messages) and UNKNOWN_CAPABILITY not in str(r.messages)
                           for r in fake.requests[1:])
            assert events[-1][1]["stop_reason"] == "FINAL_ANSWER"
            meta = next(data for name, data in events if name == "meta")
            traces = await rows(
                "select stop_reason, route_path from chat_traces where tenant_id=:t and turn_id=:turn",
                t=str(tenant), turn=meta["turn_id"],
            )
            assert traces == [{"stop_reason": "FINAL_ANSWER", "route_path": "react" if mixed else "fast"}]
            audits = await rows(
                "select resource_id, result from audit_logs where tenant_id=:t "
                "and metadata_json->>'trace_id'=:trace and action='tool.execute'", t=str(tenant), trace=meta["trace_id"],
            )
            assert audits and all(row["resource_id"] == "kb.search" and row["result"] == "success" for row in audits)
            versions = await rows(
                "select v.status from kb_document_versions v join kb_chunks c "
                "on c.document_version_id=v.id and c.tenant_id=v.tenant_id "
                "where v.tenant_id=:t and v.id=:v", t=str(tenant), v=str(version),
            )
            assert versions and all(row["status"] == "PUBLISHED" for row in versions)
            stored = await rows(
                "select content, status from conversation_messages "
                "where tenant_id=:t and trace_id=:trace and role='assistant'",
                t=str(tenant), trace=meta["trace_id"],
            )
            assert stored == [{"content": answer, "status": "completed"}]
            if mixed:
                # 上一轮原始混合消息已持久化；下轮纯知识不能把操作重新送生成。
                following = scripted_turn(fact)
                continued, _ = await chat(school, following, conversation_id=meta["conversation_id"])
                assert continued[-1][1]["stop_reason"] == "FINAL_ANSWER"
                assert len(following.requests) == 2
                assert OPERATION not in str(following.requests[-1].messages)
                assert UNKNOWN_CAPABILITY not in str(following.requests[-1].messages)

    # 知识检索故障不吞掉独立能力目录和只读边界，部分输出如实持久化。
    from app.kb.chat_retrieval import ChatRetrievalError, ChatRetriever

    async def unavailable(self: ChatRetriever, *, tenant_id: UUID, user_id: UUID,
                          query: str) -> list[dict[str, Any]]:
        raise ChatRetrievalError("CHAT_SEARCH_FAILED")

    with monkeypatch.context() as failure_patch:
        failure_patch.setattr(ChatRetriever, "search_hits", unavailable)
        fake = FakeLlm(complete_scripts=[LlmResponse(text=json.dumps(payload([
            intent(QUESTION), intent(OPERATION, "operation"),
            intent("你现在有哪些能力", "platform_capability", "catalog"),
        ]), ensure_ascii=False)), LlmResponse(text="DONE")])
        failed_events, _ = await chat(DOCUMENTS[0][0], fake, message="；".join([
            QUESTION, OPERATION, "你现在有哪些能力",
        ]))
    fixed = "".join(data["text"] for name, data in failed_events if name == "delta")
    assert "我无法代为执行该操作。暂时没有这方面的信息。" in fixed
    assert "检索你有权访问" in fixed
    assert not any(name in {"citation", "done"} for name, _ in failed_events)
    assert failed_events[-1][0] == "error" and failed_events[-1][1]["partial"] is True
    assert failed_events[-1][1]["code"] == "RETRIEVAL_FAILED"
    assert len(fake.requests) == 2  # 一次route、一次THINK，无普通生成。
    failed_meta = next(data for name, data in failed_events if name == "meta")
    stored = await rows(
        "select content, status from conversation_messages where tenant_id=:t "
        "and trace_id=:trace and role='assistant'", t=str(published[0][0]), trace=failed_meta["trace_id"],
    )
    assert stored == [{"content": fixed, "status": "partial"}]
    trace = await rows(
        "select stop_reason, error_code from chat_traces where tenant_id=:t and turn_id=:turn",
        t=str(published[0][0]), turn=failed_meta["turn_id"],
    )
    assert trace == [{"stop_reason": None, "error_code": "RETRIEVAL_FAILED"}]

    # 使用真实管理API撤回甲校文档的人群权限；乙校发布资料仍然存在。
    tenant, version = published[0]
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as client:
        response = await client.put(
            f"/api/v1/school/kb/document-versions/{version}/audiences",
            headers=await login(client, "rk-author", DOCUMENTS[0][0]),
            json={"audiences": [{"audience_type": "user", "audience_id": str((await rows(
                "select id from users where tenant_id=:t and login_id='rk-author'", t=str(tenant),
            ))[0]["id"])}]},
        )
        assert response.status_code == 200
    fake = scripted_turn(DOCUMENTS[0][2], no_evidence=True)
    events, _ = await chat(DOCUMENTS[0][0], fake)
    assert "".join(data["text"] for name, data in events if name == "delta") == "暂时没有这方面的信息。"
    assert len(fake.requests) == 1
    assert not any(name == "citation" for name, _ in events)
    assert all(title not in str(events) and fact not in str(events) for _, title, fact in DOCUMENTS)
    assert next(data for name, data in events if name == "tool_result")["hits"] == 0
    assert events[-1][1]["stop_reason"] == "CAPABILITY_FALLBACK"
