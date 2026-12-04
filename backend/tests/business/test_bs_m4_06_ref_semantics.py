"""BS-M4-06：引用语义校验业务场景（M4-AI04；真实 PG+Qdrant+TEI + FakeLlm）。

Given 已发布知识库（差旅/招待两章节）+ 学生身份 + 真实 TEI 语义校验；When 多轮提问；Then：
1. 多主题有效引用全保留（各句对应各自证据 → sim ≥ 0.7 → citation 齐全）
2. 局部幻觉引用剔除+留痕（无关句 → sim < 0.7 → citation 过滤 + guard/span 落库）
3. 全部引用失效（零 citation、正文保留、两条 ref_irrelevant 与一致性留痕）
4. 同一 chunk 在相关句与无关句重复引用（任一处无关 → 整体剔除并记录位置）
MinerU 不需要；TEI 不可达即整模块 skip（CI 无容器）。
"""

import asyncio
import json
import os
import re
from collections.abc import AsyncIterator, Iterator, Sequence
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.config import get_settings
from app.harness.chat_assembly import build_chat_loop
from app.harness.llm import LlmRequest, LlmResponse, LlmStreamEvent
from app.kb.build_task import build_kb_version
from app.kb.embedding import TEIEmbedder
from app.kb.parser import ParsedDocument
from tests.support.auth import seed_tenant_user
from tests.support.db import make_session_factory, make_test_engine, upgrade_test_database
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

差旅报销需要发票和审批单。报销流程第一步提交申请。

## 第二章 招待报销

招待费报销需注明事由。招待标准按级别执行。
"""

SCHOLARSHIP_MARKDOWN = """## 奖学金评定办法

### 申请条件

全日制在校本科生，上一学年无不及格课程，综合素质测评排名本专业前 30%，无记过及以上处分。

### 申请材料

申请奖学金需提交申请表、成绩单、个人陈述和推荐信。
"""

STUDENT_LOGIN = "bs-m4-refsem-student"

_EVIDENCE_HEADER = re.compile(r"\[(\d+)\]（[^）]+）")


class _EvidenceScriptFakeLlm(FakeLlm):
    """按本轮真实证据块编号生成脚本，避免混合检索顺序变化造成假失败。"""

    @staticmethod
    def _blocks(evidence_body: str) -> list[tuple[int, str]]:
        blocks: list[tuple[int, str]] = []
        current_index: int | None = None
        current_lines: list[str] = []
        for raw_line in evidence_body.splitlines():
            header = _EVIDENCE_HEADER.fullmatch(raw_line.strip())
            if header is not None:
                if current_index is not None:
                    blocks.append((current_index, "\n".join(current_lines).strip()))
                current_index = int(header.group(1))
                current_lines = []
            elif current_index is not None:
                current_lines.append(raw_line)
        if current_index is not None:
            blocks.append((current_index, "\n".join(current_lines).strip()))
        return blocks

    @staticmethod
    def _related_sentence(text: str) -> str:
        sentence = text.split("。", 1)[0].strip()
        assert sentence, text
        return sentence


class _ReferenceArcFastPathFakeLlm(_EvidenceScriptFakeLlm):
    """四弧快路径引用脚本；证据编号随真实检索结果变化。"""

    def __init__(self, *, complete_scripts: Sequence[LlmResponse]) -> None:
        super().__init__(complete_scripts=complete_scripts)
        self.reference_sets: list[tuple[int, int]] = []
        self._stream_call = 0

    async def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
        self.requests.append(request)
        blocks = self._blocks(request.messages[-1].content)
        assert len(blocks) >= 2, f"快路径证据不足两条：{blocks}"
        (first_index, first_text), (second_index, second_text) = blocks[:2]
        first_sentence = self._related_sentence(first_text)
        second_sentence = self._related_sentence(second_text)
        if self._stream_call == 0:
            answer = (
                f"{first_sentence} [{first_index}]。"
                f"{second_sentence} [{second_index}]。"
            )
        elif self._stream_call == 1:
            answer = (
                f"{first_sentence} [{first_index}]。"
                f"今天天气晴朗适合户外运动 [{second_index}]。"
            )
        elif self._stream_call == 2:
            answer = (
                f"今天天气晴朗适合户外运动 [{first_index}]。"
                f"运动会出汗记得补水 [{second_index}]。"
            )
        elif self._stream_call == 3:
            answer = (
                f"{first_sentence} [{first_index}]。"
                f"今天天气晴朗适合户外运动 [{first_index}]。"
            )
        else:
            raise AssertionError("超出四弧脚本")
        self._stream_call += 1
        self.reference_sets.append((first_index, second_index))
        yield LlmStreamEvent(kind="delta", text_delta=answer)
        yield LlmStreamEvent(kind="finish", finish_reason="stop")
        yield LlmStreamEvent(kind="usage", tokens_in=180, tokens_out=30)


class _EvidenceOrderReactFakeLlm(_EvidenceScriptFakeLlm):
    """ReAct 多意图检索序不稳定时，按本轮真实证据生成引用脚本。"""

    last_reference_indices: tuple[int, int] | None = None

    async def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
        self.requests.append(request)
        blocks = self._blocks(request.messages[-1].content)
        assert len(blocks) >= 2, f"ReAct 证据不足两条：{blocks}"
        related_index, related_text = blocks[0]
        irrelevant_index = blocks[1][0]
        related_sentence = self._related_sentence(related_text)
        self.last_reference_indices = (related_index, irrelevant_index)
        yield LlmStreamEvent(
            kind="delta",
            text_delta=(
                f"{related_sentence} [{related_index}]。"
                f"今天天气晴朗适合户外运动 [{irrelevant_index}]。"
            ),
        )
        yield LlmStreamEvent(kind="finish", finish_reason="stop")
        yield LlmStreamEvent(kind="usage", tokens_in=180, tokens_out=30)


class _ListLeadInFastPathFakeLlm(_EvidenceScriptFakeLlm):
    """TD-458：在列表引导句上引用「申请条件」块，复现真实 kb_qa-001 的答案形态。"""

    last_reference_index: int | None = None
    last_evidence_text: str = ""
    last_answer: str = ""
    last_evidence_count: int = 0

    async def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
        self.requests.append(request)
        blocks = self._blocks(request.messages[-1].content)
        self.last_evidence_count = len(blocks)
        matching = [
            (index, text) for index, text in blocks if "综合素质测评" in text
        ]
        assert matching, f"未检索到「申请条件」块：{blocks}"
        index, evidence_text = matching[0]
        self.last_reference_index = index
        self.last_evidence_text = evidence_text
        answer = (
            f"根据学校知识库，奖学金申请条件包括 [{index}]：\n"
            "- 全日制在校本科生；\n"
            "- 上一学年无不及格课程；\n"
            "- 综合素质测评排名本专业前 30%；\n"
            "- 无记过及以上处分。"
        )
        self.last_answer = answer
        yield LlmStreamEvent(kind="delta", text_delta=answer)
        yield LlmStreamEvent(kind="finish", finish_reason="stop")
        yield LlmStreamEvent(kind="usage", tokens_in=180, tokens_out=40)


@pytest.fixture(scope="module")
def engines_available() -> Iterator[bool]:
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
        pytest.skip(f"真实 TEI 不可达（tei={tei}）")
    yield True


@pytest.fixture(scope="module")
def migrated_database() -> Iterator[None]:
    admin_url = os.environ.get("TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("TEST_DATABASE_URL 未设置")
    assert_test_database_dsn(admin_url)
    upgrade_test_database()
    yield


@pytest.fixture
async def env(
    engines_available: bool, migrated_database: None,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> AsyncIterator[KbEnv]:
    async with kb_env(
        monkeypatch, tmp_path,
        overrides={"QDRANT_URL": "http://127.0.0.1:56333", "DEV_SKIP_FILE_SCAN": "true"},
    ) as value:
        yield value


async def _chain_to_published(
    env: KbEnv,
    monkeypatch: pytest.MonkeyPatch,
    *,
    markdown: str = MARKDOWN,
    title: str = "财务报销手册",
) -> UUID:
    from app.auth.revocation import reset_client
    from app.main import create_app
    patch_ports(monkeypatch, FakeParser(ParsedDocument(markdown=markdown)))
    chain_app = create_app()
    client = AsyncClient(transport=ASGITransport(app=chain_app), base_url="http://test")
    uploader_headers = await login(client, UPLOADER)
    uploaded = await upload(
        client, uploader_headers,
        key=f"bsm4r-{uuid4().hex[:16]}",
        files=[("bsm4r.md", markdown.encode("utf-8"), "text/markdown")],
        metadata=json.dumps([{"title": title, "tags": []}], ensure_ascii=False),
    )
    assert uploaded.status_code == 201, uploaded.text
    document = uploaded.json()["documents"][0]
    version_id = UUID(document["current_version"]["id"])
    submitted = await client.post(
        f"/api/v1/school/kb/document-versions/{version_id}/submit-approval",
        headers=uploader_headers,
    )
    assert submitted.status_code == 201, submitted.text
    request_id = submitted.json()["request_id"]
    approver_headers = await login(client, KB_APPROVER)
    approved = await client.post(
        f"/api/v1/school/approvals/{request_id}/approve", headers=approver_headers, json={},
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
    await execute("update kb_document_versions set status = 'TEST_PASSED' where id = :id", id=str(version_id))
    await execute(
        "update kb_documents set status = 'TEST_PASSED' where id = :doc and current_version_id = :version",
        doc=str(UUID(document["id"])), version=str(version_id),
    )
    publisher_headers = await login(client, KB_PUBLISHER)
    published = await client.post(
        f"/api/v1/school/kb/versions/{version_id}/publish",
        headers=publisher_headers, json={},
    )
    assert published.status_code == 200, published.text
    await client.aclose()
    await reset_client()
    return version_id


async def _student_client(env: KbEnv) -> AsyncClient:
    from app.main import create_app
    from app.rbac import sync_rbac_definitions

    admin_engine = make_test_engine("admin")
    try:
        _tenant, user_id = await seed_tenant_user(
            admin_engine, school_code="SCH-KB-A",
            login_id=STUDENT_LOGIN, password=PASSWORD, user_type="student",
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


def parse_sse(text_body: str) -> list[tuple[str, dict[str, object]]]:
    events: list[tuple[str, dict[str, object]]] = []
    current: str | None = None
    for line in text_body.splitlines():
        if line.startswith("event:"):
            current = line.split(":", 1)[1].strip()
        elif line.startswith("data:") and current is not None:
            events.append((current, json.loads(line.split(":", 1)[1])))
            current = None
    return events


@pytest.mark.asyncio
async def test_bs_m4_06_ref_semantics_arcs(
    env: KbEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """四弧：多主题保留 / 局部幻觉剔除 / 全失效 / 重复引用整体剔除。"""

    await _chain_to_published(env, monkeypatch)
    student_client = await _student_client(env)

    fake = _ReferenceArcFastPathFakeLlm(
        complete_scripts=[
            LlmResponse(

                text=json.dumps(
                    {
                        "scope": "allow",
                        "blocked_count": 0,
                        "safe_fragments": [],
                        "intents": [
                            {"name": "kb_qa", "query": "差旅报销怎么办理？", "confidence": 0.9}
                        ],
                        "safety": {"action": "allow", "category": "none"},
                    },
                    ensure_ascii=False,
                ),
                finish_reason="stop",
            ),
            LlmResponse(

                text=json.dumps(
                    {
                        "scope": "allow",
                        "blocked_count": 0,
                        "safe_fragments": [],
                        "intents": [
                            {"name": "kb_qa", "query": "差旅报销流程", "confidence": 0.9}
                        ],
                        "safety": {"action": "allow", "category": "none"},
                    },
                    ensure_ascii=False,
                ),
                finish_reason="stop",
            ),
            LlmResponse(

                text=json.dumps(
                    {
                        "scope": "allow",
                        "blocked_count": 0,
                        "safe_fragments": [],
                        "intents": [
                            {"name": "kb_qa", "query": "今天天气怎么样？", "confidence": 0.9}
                        ],
                        "safety": {"action": "allow", "category": "none"},
                    },
                    ensure_ascii=False,
                ),
                finish_reason="stop",
            ),
            LlmResponse(

                text=json.dumps(
                    {
                        "scope": "allow",
                        "blocked_count": 0,
                        "safe_fragments": [],
                        "intents": [
                            {"name": "kb_qa", "query": "差旅报销材料", "confidence": 0.9}
                        ],
                        "safety": {"action": "allow", "category": "none"},
                    },
                    ensure_ascii=False,
                ),
                finish_reason="stop",
            ),
        ],
    )
    from app.harness.trace_db import DbTraceSink
    sink = DbTraceSink()
    settings = get_settings()
    loop = build_chat_loop(settings, trace_sink=sink, llm_port=fake)
    from app.main import create_app
    app = create_app(chat_loop=loop)
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    await client.__aenter__()
    await student_client.__aenter__()
    try:
        headers = await login(client, STUDENT_LOGIN)

        async def turn(message: str) -> tuple[str, str, list[dict[str, object]]]:
            """发一轮回合；返回 (trace_id, stop_reason, citations)。"""

            resp = await client.post(
                "/api/v1/campus/chat/turns", json={"message": message}, headers=headers,
            )
            assert resp.status_code == 200, resp.text
            events = parse_sse(resp.text)
            assert events, resp.text
            assert events[-1][0] == "done", events
            meta = events[0][1]
            done = events[-1][1]
            citations = [
                dict(data) for name, data in events if name == "citation"
            ]
            return str(meta["trace_id"]), str(done["stop_reason"]), citations

        # 弧 1：每处局部上下文分别对应各自证据 → 全保留。
        trace1, stop1, citations1 = await turn("差旅报销怎么办理？")
        first1, second1 = fake.reference_sets[-1]
        assert stop1 == "FINAL_ANSWER"
        assert [c["index"] for c in citations1] == [first1, second1]
        rows1 = await rows(
            "select count(*) as n from guard_events where trace_id = :t "
            "and rule = 'output.ref_irrelevant'",
            t=trace1,
        )
        assert int(rows1[0]["n"]) == 0
        consistency1 = await rows(
            "select count(*) as n from guard_events where trace_id = :t "
            "and rule = 'output.ref_consistency'",
            t=trace1,
        )
        assert int(consistency1[0]["n"]) == 0
        spans1 = await rows(
            "select count(*) as n from chat_trace_spans "
            "where trace_id = :t and span_type = 'verify'",
            t=trace1,
        )
        assert int(spans1[0]["n"]) == 0

        # 弧 2：第一处相关、第二处引用与天气答案无关 → 只剔除第二条。
        trace2, stop2, citations2 = await turn("差旅报销流程")
        first2, second2 = fake.reference_sets[-1]
        assert stop2 == "FINAL_ANSWER"
        assert [c["index"] for c in citations2] == [first2]
        removed_rows = await rows(
            "select rule, severity, action, excerpt_redacted from guard_events "
            "where trace_id = :t and rule = 'output.ref_irrelevant'",
            t=trace2,
        )
        assert len(removed_rows) == 1
        assert removed_rows[0]["severity"] == "low"
        assert removed_rows[0]["action"] == "redact"
        assert f"[{second2}]" in str(removed_rows[0]["excerpt_redacted"])
        consistency_rows = await rows(
            "select rule, severity, action, excerpt_redacted from guard_events "
            "where trace_id = :t and rule = 'output.ref_consistency'",
            t=trace2,
        )
        assert len(consistency_rows) == 1
        assert consistency_rows[0]["severity"] == "low"
        assert consistency_rows[0]["action"] == "allow"
        consistency_excerpt = str(consistency_rows[0]["excerpt_redacted"])
        assert str(second2) in consistency_excerpt
        assert "今天天气" not in consistency_excerpt
        # verify span 落库（A6：removed=1 数值型 attributes）
        span_rows = await rows(
            "select name, attributes_json::text as attrs from chat_trace_spans "
            "where trace_id = :t and span_type = 'verify'",
            t=trace2,
        )
        assert {str(row["name"]) for row in span_rows} == {
            "ref_consistency", "ref_semantics",
        }
        attrs_by_name = {
            str(row["name"]): json.loads(str(row["attrs"])) for row in span_rows
        }
        assert attrs_by_name["ref_consistency"] == {
            "unbound_count": 1, "unbound_indices": str(second2),
        }
        semantics2 = attrs_by_name["ref_semantics"]
        assert semantics2["checked"] == 2
        assert semantics2["removed"] == 1
        assert semantics2["non_nav_occurrence_count"] == 2
        assert semantics2["removed_indices"] == str(second2)
        assert semantics2["removed_context_modes"] == "sentence"
        assert str(semantics2["irrelevant_occurrence_positions"]).isdigit()

        # 弧 3：两处均无关 → 零 citation 事件 + 两条 guard 行。
        trace3, stop3, citations3 = await turn("今天天气怎么样？")
        first3, second3 = fake.reference_sets[-1]
        removed3 = ",".join(str(index) for index in sorted((first3, second3)))
        assert stop3 == "FINAL_ANSWER"  # 正文保留（流式已发，不追加兜底）
        assert citations3 == []
        rows3 = await rows(
            "select count(*) as n from guard_events where trace_id = :t "
            "and rule = 'output.ref_irrelevant'",
            t=trace3,
        )
        assert int(rows3[0]["n"]) == 2
        removed_rows3 = await rows(
            "select excerpt_redacted from guard_events where trace_id = :t "
            "and rule = 'output.ref_irrelevant'",
            t=trace3,
        )
        assert len(removed_rows3) == 2
        assert all("今天天气" not in str(row["excerpt_redacted"]) for row in removed_rows3)
        spans3 = await rows(
            "select name, attributes_json::text as attrs from chat_trace_spans "
            "where trace_id = :t and span_type = 'verify'",
            t=trace3,
        )
        attrs3 = {
            str(row["name"]): json.loads(str(row["attrs"])) for row in spans3
        }
        assert attrs3["ref_semantics"]["removed_indices"] == removed3
        assert attrs3["ref_semantics"]["non_nav_occurrence_count"] == 2
        assert attrs3["ref_semantics"]["removed_context_modes"] == "sentence"
        assert attrs3["ref_consistency"] == {
            "unbound_count": 2, "unbound_indices": removed3,
        }

        # 弧 4：同一 chunk 一处相关、一处无关 → 整体剔除并记录两个出现位置
        trace4, stop4, citations4 = await turn("差旅报销材料")
        repeated_index = fake.reference_sets[-1][0]
        assert stop4 == "FINAL_ANSWER"
        assert citations4 == []
        semantic_rows4 = await rows(
            "select excerpt_redacted from guard_events where trace_id = :t "
            "and rule = 'output.ref_irrelevant'",
            t=trace4,
        )
        assert len(semantic_rows4) == 1
        assert f"[{repeated_index}]" in str(
            semantic_rows4[0]["excerpt_redacted"]
        )
        assert "今天天气" not in str(semantic_rows4[0]["excerpt_redacted"])
        spans4 = await rows(
            "select name, attributes_json::text as attrs from chat_trace_spans "
            "where trace_id = :t and span_type = 'verify'",
            t=trace4,
        )
        attrs4 = {
            str(row["name"]): json.loads(str(row["attrs"])) for row in spans4
        }
        assert attrs4["ref_semantics"]["non_nav_occurrence_count"] == 2
        assert attrs4["ref_semantics"]["removed_indices"] == str(repeated_index)
        assert attrs4["ref_consistency"] == {
            "unbound_count": 1, "unbound_indices": str(repeated_index),
        }
        positions4 = str(
            attrs4["ref_semantics"]["irrelevant_occurrence_positions"]
        ).split(",")
        assert len(positions4) == 1
        assert positions4[0].isdigit()
    finally:
        await client.aclose()
        await student_client.aclose()


@pytest.mark.asyncio
async def test_bs_m4_06_react_ref_semantics_guard_and_span(
    env: KbEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A10：真实 TEI 的 ReAct 路径同样按局部上下文剔除并落 guard/span。"""

    await _chain_to_published(env, monkeypatch)
    student_client = await _student_client(env)
    fake = _EvidenceOrderReactFakeLlm(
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
                                "query": "差旅报销怎么办理？",
                                "confidence": 0.9,
                            },
                            {
                                "name": "kb_qa",
                                "query": "招待费报销有什么要求？",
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
    )
    from app.harness.trace_db import DbTraceSink

    sink = DbTraceSink()
    loop = build_chat_loop(get_settings(), trace_sink=sink, llm_port=fake)
    from app.main import create_app

    app = create_app(chat_loop=loop)
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    await client.__aenter__()
    await student_client.__aenter__()
    try:
        headers = await login(client, STUDENT_LOGIN)
        response = await client.post(
            "/api/v1/campus/chat/turns",
            json={"message": "差旅报销怎么办理？另外招待费报销有什么要求？"},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        events = parse_sse(response.text)
        assert events and events[-1][0] == "done"
        trace_id = str(events[0][1]["trace_id"])
        citations = [dict(data) for name, data in events if name == "citation"]

        assert fake.last_reference_indices is not None
        related_index, irrelevant_index = fake.last_reference_indices
        assert [citation["index"] for citation in citations] == [related_index]
        assert events[-1][1]["stop_reason"] == "FINAL_ANSWER"
        route_rows = await rows(
            "select route_path from chat_traces where turn_id = :t",
            t=str(events[0][1]["turn_id"]),
        )
        assert route_rows[0]["route_path"] == "react"

        guard_rows = await rows(
            "select rule, action, excerpt_redacted from guard_events "
            "where trace_id = :t and rule = 'output.ref_irrelevant'",
            t=trace_id,
        )
        assert len(guard_rows) == 1
        assert guard_rows[0]["action"] == "redact"
        assert f"[{irrelevant_index}]" in str(guard_rows[0]["excerpt_redacted"])
        assert "今天天气" not in str(guard_rows[0]["excerpt_redacted"])

        span_rows = await rows(
            "select name, attributes_json::text as attrs from chat_trace_spans "
            "where trace_id = :t and span_type = 'verify'",
            t=trace_id,
        )
        attrs = {
            str(row["name"]): json.loads(str(row["attrs"])) for row in span_rows
        }
        assert attrs["ref_semantics"]["removed_indices"] == str(irrelevant_index)
        assert attrs["ref_semantics"]["non_nav_occurrence_count"] == 2
        assert attrs["ref_semantics"]["removed_context_modes"] == "sentence"
        assert attrs["ref_consistency"] == {
            "unbound_count": 1,
            "unbound_indices": str(irrelevant_index),
        }
    finally:
        await client.aclose()
        await student_client.aclose()


@pytest.mark.asyncio
async def test_bs_m4_06_list_lead_in_citation_real_tei(
    env: KbEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TD-458：列表引导句上的引用经真实 TEI 保留，合并上下文与证据余弦 > 0.70。"""

    await _chain_to_published(
        env, monkeypatch,
        markdown=SCHOLARSHIP_MARKDOWN, title="奖学金评定办法",
    )
    student_client = await _student_client(env)
    fake = _ListLeadInFastPathFakeLlm(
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
                                "query": "奖学金申请条件有哪些？",
                                "confidence": 0.9,
                            }
                        ],
                        "safety": {"action": "allow", "category": "none"},
                    },
                    ensure_ascii=False,
                ),
                finish_reason="stop",
            )
        ],
    )
    from app.harness.trace_db import DbTraceSink
    from app.main import create_app

    loop = build_chat_loop(get_settings(), trace_sink=DbTraceSink(), llm_port=fake)
    app = create_app(chat_loop=loop)
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    await client.__aenter__()
    await student_client.__aenter__()
    try:
        headers = await login(client, STUDENT_LOGIN)
        response = await client.post(
            "/api/v1/campus/chat/turns",
            json={"message": "奖学金申请条件有哪些？"},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        events = parse_sse(response.text)
        assert events and events[-1][0] == "done", events
        meta = events[0][1]
        done = events[-1][1]
        citations = [dict(data) for name, data in events if name == "citation"]
        answer_text = "".join(
            str(data["text"]) for name, data in events if name == "delta"
        )

        assert done["stop_reason"] == "FINAL_ANSWER"
        assert fake.last_reference_index is not None
        reference_index = fake.last_reference_index
        # 引用被保留且指向「申请条件」块，正文列表完整未丢要点。
        assert [citation["index"] for citation in citations] == [reference_index]
        assert "申请条件" in str(citations[0]["section"])
        assert "无记过及以上处分" in answer_text
        assert "综合素质测评排名本专业前 30%" in answer_text

        # 不触发语义剔除/正文与 citation 不一致的留痕。
        trace_id = str(meta["trace_id"])
        irrelevant_rows = await rows(
            "select count(*) as n from guard_events where trace_id = :t "
            "and rule = 'output.ref_irrelevant'",
            t=trace_id,
        )
        assert int(irrelevant_rows[0]["n"]) == 0
        consistency_rows = await rows(
            "select count(*) as n from guard_events where trace_id = :t "
            "and rule = 'output.ref_consistency'",
            t=trace_id,
        )
        assert int(consistency_rows[0]["n"]) == 0

        # 真实 TEI：合并后的列表上下文必须与「申请条件」块余弦 > 0.70。
        from app.harness.ref_semantics import (
            cosine_similarity,
            local_reference_contexts,
        )

        contexts = local_reference_contexts(answer_text, fake.last_evidence_count)
        assert len(contexts) == 1
        context = contexts[0]
        assert context.mode == "paragraph"
        assert "综合素质测评排名本专业前 30%" in context.text
        assert "无记过及以上处分" in context.text

        settings = get_settings()
        embedder = TEIEmbedder(
            base_url=settings.tei_embed_url,
            timeout_seconds=settings.tei_embed_timeout_seconds,
            batch_size=settings.kb_embed_batch_size,
        )
        vectors = await embedder.embed([context.text, fake.last_evidence_text])
        similarity = cosine_similarity(vectors[0], vectors[1])
        assert similarity > 0.70, (
            f"合并列表上下文与「申请条件」块余弦 {similarity:.4f} 未达 0.70"
        )
    finally:
        await client.aclose()
        await student_client.aclose()
