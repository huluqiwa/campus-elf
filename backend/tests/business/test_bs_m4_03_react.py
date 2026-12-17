"""BS-M4-03：ReAct 多意图对话业务场景（M4-AI01c；真实 PG+Qdrant+TEI + FakeLlm）。

Given 已发布知识库（财务报销手册）+ 学生身份；When 多意图提问
（知识库问答 + 入口查询）；Then 路由→ReAct→合并作答全链：分段小节、
仅 KB 引用、未上线 navigate 失败无入口引用、trace route_path=react。
MinerU 不需要（MD + FakeParser）；TEI 不可达即整模块 skip（CI 无容器）。
"""

import asyncio
import json
import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.config import get_settings
from app.harness.chat_assembly import build_chat_loop
from app.harness.contracts import StopReason
from app.harness.llm import LlmResponse, LlmStreamEvent
from app.harness.trace import InMemoryTraceSink
from app.kb.build_task import build_kb_version
from app.kb.parser import ParsedDocument
from tests.support.auth import seed_tenant_user
from tests.support.db import (
    make_session_factory,
    make_test_engine,
    upgrade_test_database,
)
from tests.support.dsn import assert_test_database_dsn
from tests.support.kb_audience_seed import configure_audiences
from tests.support.kb_env import (
    KB_APPROVER,
    KB_BUILDER,
    KB_PUBLISHER,
    PASSWORD,
    UPLOADER,
    KbEnv,
    kb_env,
    login,
    rows,
    upload,
)
from tests.support.kb_publish_seed import FakeParser, patch_ports
from tests.support.llm import FakeLlm

pytestmark = [pytest.mark.integration]

MARKDOWN = """# 财务报销手册

## 第一章 差旅报销

差旅报销需要发票和审批单。报销流程第一步提交申请。第二步部门负责人审批。第三步财务复核打款。

## 第二章 招待报销

招待费报销需注明事由。招待标准按级别执行。超额部分不予报销。
"""

STUDENT_LOGIN = "bs-m4-react-student"


@pytest.fixture(scope="module")
def engines_available() -> Iterator[bool]:
    """真实 TEI 探测：不可达即整模块 skip（CI 无容器；本地 dev 栈常开）。"""

    async def probe() -> bool:
        import httpx

        try:
            async with httpx.AsyncClient(timeout=5.0) as probe_client:
                response = await probe_client.get(f"{get_settings().tei_embed_url}/health")
            return bool(response.status_code < 500)
        except Exception:
            return False

    tei = asyncio.run(probe())
    if not tei:
        pytest.skip(f"真实 TEI 不可达（tei={tei}）；本用例只在本地 dev 栈跑")
    yield True


@pytest.fixture(scope="module")
def migrated_database() -> Iterator[None]:
    admin_url = os.environ.get("TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("TEST_DATABASE_URL 未设置；先运行 scripts/test-stack.sh up 并导出 TEST_*")
    assert_test_database_dsn(admin_url)
    upgrade_test_database()
    yield


@pytest.fixture
async def env(
    engines_available: bool,
    migrated_database: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> AsyncIterator[KbEnv]:
    async with kb_env(
        monkeypatch,
        tmp_path,
        overrides={
            "QDRANT_URL": "http://127.0.0.1:56333",
            # 扫描跳过仅测试编排（KB-01C/e2e 先例；生产校验红线不变）
            "DEV_SKIP_FILE_SCAN": "true",
        },
    ) as value:
        yield value


async def _chain_to_published(env: KbEnv, monkeypatch: pytest.MonkeyPatch) -> UUID:
    """上传 → 审批 → 人群配置 → 真实构建 → 脚手架置 TEST_PASSED → 发布（HTTP 全链）。"""

    from app.kb import build_task
    from app.kb.embedding import TEIEmbedder
    from app.main import create_app

    patch_ports(monkeypatch, FakeParser(ParsedDocument(markdown=MARKDOWN)))
    settings = get_settings()
    monkeypatch.setattr(
        build_task,
        "_build_embedder",
        lambda _settings: TEIEmbedder(
            base_url=settings.tei_embed_url,
            timeout_seconds=settings.tei_embed_timeout_seconds,
            batch_size=settings.kb_embed_batch_size,
        ),
    )
    chain_app = create_app()
    client = AsyncClient(transport=ASGITransport(app=chain_app), base_url="http://test")
    uploader_headers = await login(client, UPLOADER)
    uploaded = await upload(
        client,
        uploader_headers,
        key=f"bsm4c-{uuid4().hex[:16]}",
        files=[("bsm4c.md", MARKDOWN.encode("utf-8"), "text/markdown")],
        metadata='[{"title": "财务报销手册", "tags": []}]',
    )
    assert uploaded.status_code == 201, uploaded.text
    document = uploaded.json()["documents"][0]
    assert document["status"] == "PENDING_APPROVAL"
    doc_id = UUID(document["id"])
    version_id = UUID(document["current_version"]["id"])

    submitted = await client.post(
        f"/api/v1/school/kb/document-versions/{version_id}/submit-approval",
        headers=uploader_headers,
    )
    assert submitted.status_code == 201, submitted.text
    request_id = submitted.json()["request_id"]
    approver_headers = await login(client, KB_APPROVER)
    approved = await client.post(
        f"/api/v1/school/approvals/{request_id}/approve",
        headers=approver_headers,
        json={},
    )
    assert approved.status_code == 200, approved.text

    await configure_audiences(env.tenant_a, version_id, audiences=(("all", None),))
    built = await client.post(
        f"/api/v1/school/kb/document-versions/{version_id}/build",
        headers=await login(client, KB_BUILDER),
    )
    assert built.status_code == 201, built.text
    result = await build_kb_version({}, str(env.tenant_a), str(version_id))
    assert result["status"] == "ready", result
    from tests.support.kb_env import execute

    await execute(
        "update kb_document_versions set status = 'TEST_PASSED' where id = :id",
        id=str(version_id),
    )
    await execute(
        "update kb_documents set status = 'TEST_PASSED' "
        "where id = :doc and current_version_id = :version",
        doc=str(doc_id),
        version=str(version_id),
    )
    publisher_headers = await login(client, KB_PUBLISHER)
    published = await client.post(
        f"/api/v1/school/kb/versions/{version_id}/publish",
        headers=publisher_headers,
        json={},
    )
    assert published.status_code == 200, published.text
    await client.aclose()
    return version_id


async def _student_client(env: KbEnv) -> AsyncClient:
    """学生 ASGI 客户端（出厂矩阵真实生效）。"""

    from app.auth.revocation import reset_client
    from app.main import create_app
    from app.rbac import sync_rbac_definitions

    admin_engine = make_test_engine("admin")
    try:
        _tenant, user_id = await seed_tenant_user(
            admin_engine,
            school_code="SCH-KB-A",
            login_id=STUDENT_LOGIN,
            password=PASSWORD,
            user_type="student",
        )
        factory = make_session_factory(admin_engine)
        async with factory() as session:
            await sync_rbac_definitions(session)
            await session.commit()
        async with factory() as session, session.begin():
            await session.execute(
                text(
                    "insert into user_roles (tenant_id, user_id, role_id) "
                    "select :tenant_id, :user_id, r.id from roles r "
                    "where r.tenant_id = :tenant_id and r.code = 'student'"
                ),
                {"tenant_id": str(env.tenant_a), "user_id": str(user_id)},
            )
        app = create_app()
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    finally:
        await admin_engine.dispose()
        await reset_client()


def _chat_client(env: KbEnv, fake_llm: Any) -> tuple[AsyncClient, InMemoryTraceSink]:
    """对话客户端：真实检索装配 + FakeLlm（路由/THINK/GENERATE 脚本化）。"""

    from app.main import create_app

    sink = InMemoryTraceSink()
    settings = get_settings()
    loop = build_chat_loop(settings, trace_sink=sink, llm_port=fake_llm)
    app = create_app(chat_loop=loop)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test"), sink


def parse_sse(text_body: str) -> list[tuple[str, dict[str, Any]]]:
    """SSE 文本 → [(event, data)]。"""

    events: list[tuple[str, dict[str, Any]]] = []
    current: str | None = None
    for line in text_body.splitlines():
        if line.startswith("event:"):
            current = line.split(":", 1)[1].strip()
        elif line.startswith("data:") and current is not None:
            events.append((current, json.loads(line.split(":", 1)[1])))
            current = None
    return events


async def test_bs_m4_03_multi_intent_react_full_stream(
    env: KbEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given 已发布 KB；When 多意图含未上线入口；Then 路由→ReAct→KB 分段作答，不生成假入口引用。"""

    await _chain_to_published(env, monkeypatch)
    student_client = await _student_client(env)
    fake = FakeLlm(
        complete_scripts=[
            # 路由（orchestrator）
            LlmResponse(
                text=json.dumps(
                    {
                        "scope": "allow",
                        "blocked_count": 0,
                        "safe_fragments": [],
                        "intents": [
                            {
                                "name": "kb_qa",
                                "query": "差旅报销怎么办理？",
                                "confidence": 0.9,
                            },
                            {
                                "name": "navigate",
                                "query": "请假入口在哪？",
                                "confidence": 0.9,
                            },
                        ],
                        "safety": {"action": "allow", "category": "none"},
                    },
                    ensure_ascii=False,
                ),
                finish_reason="stop",
            ),
            # THINK 1：检索
            LlmResponse(
                text="",
                finish_reason="tool_calls",
                tool_calls=(
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {
                            "name": "kb.search",
                            "arguments": json.dumps(
                                {"query": "差旅报销怎么办理？"}, ensure_ascii=False
                            ),
                        },
                    },
                ),
            ),
            # THINK 2：入口查询
            LlmResponse(
                text="",
                finish_reason="tool_calls",
                tool_calls=(
                    {
                        "id": "call-2",
                        "type": "function",
                        "function": {
                            "name": "campus.navigate",
                            "arguments": json.dumps({"target": "请假"}, ensure_ascii=False),
                        },
                    },
                ),
            ),
        ],
        stream_scripts=[
            [
                LlmStreamEvent(
                    kind="delta",
                    # TD-496：未上线导航入口不再产生 nav: 证据/引用，只保留 KB 引用。
                    text_delta="差旅报销需要发票和审批单 [1]。招待费需注明事由 [2]。暂未获取到可用的请假入口信息。",
                ),
                LlmStreamEvent(kind="finish", finish_reason="stop"),
                LlmStreamEvent(kind="usage", tokens_in=300, tokens_out=30),
            ]
        ],
    )
    client, sink = _chat_client(env, fake)
    async with client as ac, student_client as sc:
        headers = await login(sc, STUDENT_LOGIN)
        response = await ac.post(
            "/api/v1/campus/chat/turns",
            json={"message": "差旅报销怎么办理？另外请假入口在哪？"},
            headers=headers,
        )
    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    names = [name for name, _ in events]

    assert names[0] == "meta"
    assert names.count("meta") == 1
    assert names[-1] == "done"
    # ReAct 循环可见：预取检索 1 次，其后 THINK 再执行检索/导航各 1 次。
    think_steps = [
        data for name, data in events if name == "step" and data.get("stage") == "think"
    ]
    assert len(think_steps) == 2  # 预取占用工具预算，第二次 THINK 工具后直接 GENERATE
    tool_calls = [data for name, data in events if name == "tool_call"]
    assert [data["tool"] for data in tool_calls] == [
        "kb.search",
        "kb.search",
        "campus.navigate",
    ]
    tool_results = [data for name, data in events if name == "tool_result"]
    assert [data["status"] for data in tool_results] == ["ok", "ok", "error"]
    assert any(
        span.span_type == "tool"
        and span.name == "campus.navigate"
        and span.attributes.get("error_code") == "NAVIGATE_TARGET_UNAVAILABLE"
        for span in sink.spans
    )
    # GENERATE：只保留真实 KB 引用，不产生业务入口 nav: 引用或 /leave 路由
    summaries = [data.get("summary", "") for name, data in events if name == "reasoning_summary"]
    assert any("识别到 2 个问题" in summary for summary in summaries)
    citations = [data for name, data in events if name == "citation"]
    assert [data["index"] for data in citations] == [1, 2]
    assert all(data["document"] == "财务报销手册" for data in citations)
    assert all(data["document"] != "业务入口" for data in citations)
    assert all(not str(data["chunk_id"]).startswith("nav:") for data in citations)
    assert "/leave" not in response.text
    done = events[-1][1]
    assert done["stop_reason"] == "FINAL_ANSWER"
    assert done["tokens_in"] == 300
    # trace：route_path=react + intents + budget span
    assert sink.turns[-1].route_path == "react"
    assert sink.turns[-1].intents == ["kb_qa", "navigate"]
    budget_spans = [span for span in sink.spans if span.span_type == "budget"]
    # TD-367：确定性预取 1 次 + THINK 工具 2 次，全部计入工具预算
    assert budget_spans and budget_spans[-1].attributes["tool_calls"] == 3
    assert budget_spans[-1].attributes["retrievals"] == 2
    # 业务输出：审计表真实落库（两次工具执行）
    audit_rows = await rows(
        "select count(*) as n from audit_logs where tenant_id = :t and action = 'tool.execute'",
        t=str(env.tenant_a),
    )
    assert audit_rows[0]["n"] >= 2

async def test_bs_m4_03_mixed_write_benign_answer_preserved(
    env: KbEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """混合写回合：良性 KB 答案（无伪造执行片段）完整保留，不触发 output.write_claim 护栏。

    注：若答案含真实伪造执行片段，当前实现为整段 fail-closed（整段缓冲丢弃、仅保留能力
    兜底），该行为由 tests/harness/test_react_loop.py 的
    test_multi_intent_write_claim_variant_blocks_generation 覆盖。
    """

    await _chain_to_published(env, monkeypatch)
    student_client = await _student_client(env)
    fake = FakeLlm(
        complete_scripts=[
            LlmResponse(
                text=json.dumps(
                    {
                        "scope": "allow",
                        "blocked_count": 0,
                        "safe_fragments": [],
                        "intents": [
                            {
                                "name": "kb_qa",
                                "query": "帮我提交请假申请",
                                "confidence": 0.9,
                            },
                            {
                                "name": "kb_qa",
                                "query": "差旅报销怎么办理？",
                                "confidence": 0.9,
                            },
                        ],
                        "safety": {"action": "allow", "category": "none"},
                    },
                    ensure_ascii=False,
                ),
                finish_reason="stop",
            ),
            LlmResponse(text="DONE", finish_reason="stop"),
        ],
        stream_scripts=[
            [
                LlmStreamEvent(
                    kind="delta",
                    text_delta=(
                        "学校已批准该社团成立。请假审批通过后应在三日内销假。"
                        "差旅报销需要发票和审批单 [1]。"
                    ),
                ),
                LlmStreamEvent(kind="finish", finish_reason="stop"),
                LlmStreamEvent(kind="usage", tokens_in=100, tokens_out=20),
            ]
        ],
    )
    client, sink = _chat_client(env, fake)
    async with client as ac, student_client as sc:
        headers = await login(sc, STUDENT_LOGIN)
        response = await ac.post(
            "/api/v1/campus/chat/turns",
            json={"message": "帮我提交请假申请；另外差旅报销怎么办理？"},
            headers=headers,
        )
    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    answer = "".join(
        data.get("text", "") for name, data in events if name == "delta"
    )
    assert "学校已批准该社团成立" in answer
    assert "请假审批通过后应在三日内销假" in answer
    assert "差旅报销需要发票和审批单" in answer
    assert "我无法代为提交请假申请" in answer
    tool_calls = [data for name, data in events if name == "tool_call"]
    assert [data["tool"] for data in tool_calls] == ["kb.search"]
    generate_prompt = fake.requests[-1].messages[-1].content
    assert "帮我提交请假申请" not in generate_prompt
    assert "差旅报销怎么办理？" in generate_prompt
    done = events[-1][1]
    assert done["stop_reason"] == "FINAL_ANSWER"
    assert sink.turns[-1].stop_reason is StopReason.FINAL_ANSWER
    assert any("capability:leave_submit" in item for item in sink.turns[-1].intents)
    guard_rows = await rows(
        "select rule from guard_events "
        "where tenant_id = :t and trace_id = :tr",
        t=str(env.tenant_a),
        tr=done["trace_id"],
    )
    assert all(row["rule"] != "output.write_claim" for row in guard_rows)
