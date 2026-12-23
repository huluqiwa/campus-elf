"""M6-SAAS-01A 模型适配器接线：TEI Authorization、Disabled 端口与装配函数选择。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.config import Settings
from app.db.models.kb import KbDocument, KbDocumentVersion
from app.db.repository import ScopeBypass
from app.harness.chat_assembly import build_chat_loop
from app.harness.trace import InMemoryTraceSink
from app.kb import build_task, retrieval_test, test_task
from app.kb.embedding import DisabledEmbedder, EmbeddingError, TEIEmbedder
from app.kb.rerank import DisabledReranker, RerankError, TEIReranker
from app.rbac.scopes import DataScopeContext


class _Stop(Exception):
    pass


_RETRIEVAL_DOC_ID = uuid4()


class _FakeQdrantClient:
    def __init__(self, **_kwargs: Any) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class _FakeScalarResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _FakeScalarResult:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _FakeSession:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    async def execute(self, _stmt: Any) -> _FakeScalarResult:
        return _FakeScalarResult(self._rows)


class _FakeQuery:
    def where(self, *_args: Any, **_kwargs: Any) -> _FakeQuery:
        return self

    def order_by(self, *_args: Any, **_kwargs: Any) -> _FakeQuery:
        return self


class _FakeTestRepo:
    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    async def get(self, key: UUID) -> Any:
        return SimpleNamespace(id=key)

    def base_query(self) -> _FakeQuery:
        return _FakeQuery()


class _FakeRetrievalRepo:
    def __init__(self, _session: Any, model: type[Any], *_args: Any, **_kwargs: Any) -> None:
        self._model = model

    async def get(self, key: UUID) -> Any:
        if self._model is KbDocumentVersion:
            return SimpleNamespace(id=key, document_id=_RETRIEVAL_DOC_ID, status="READY")
        if self._model is KbDocument:
            return SimpleNamespace(id=key, title="检索测试文档")
        raise AssertionError(f"unexpected model: {self._model}")


@pytest.mark.asyncio
async def test_tei_embedder_sends_bearer_header_when_key_configured() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json=[[0.1, 0.2]])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        embedder = TEIEmbedder(
            base_url="http://embed.test",
            timeout_seconds=5,
            batch_size=8,
            api_key="tei-secret-key",
            client=client,
        )
        vectors = await embedder.embed(["hello"])

    assert vectors == [[0.1, 0.2]]
    assert seen == ["Bearer tei-secret-key"]


@pytest.mark.asyncio
async def test_tei_reranker_sends_bearer_header_when_key_configured() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json=[{"index": 0, "score": 0.9}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        reranker = TEIReranker(
            base_url="http://rerank.test",
            timeout_seconds=5,
            batch_size=8,
            api_key="rerank-secret-key",
            client=client,
        )
        scores = await reranker.rerank(query="q", texts=["doc"])

    assert scores == [0.9]
    assert seen == ["Bearer rerank-secret-key"]


@pytest.mark.asyncio
async def test_tei_adapters_omit_authorization_without_key() -> None:
    seen: list[str | None] = []

    def embed_handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json=[[0.1]])

    def rerank_handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json=[{"index": 0, "score": 0.5}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(embed_handler)) as client:
        await TEIEmbedder(
            base_url="http://embed.test", timeout_seconds=5, batch_size=8, client=client
        ).embed(["x"])
    async with httpx.AsyncClient(transport=httpx.MockTransport(rerank_handler)) as client:
        await TEIReranker(
            base_url="http://rerank.test", timeout_seconds=5, batch_size=8, client=client
        ).rerank(query="q", texts=["x"])

    assert seen == [None, None]


@pytest.mark.asyncio
async def test_disabled_ports_fail_closed_without_network() -> None:
    with pytest.raises(EmbeddingError) as embed_exc:
        await DisabledEmbedder().embed(["x"])
    assert embed_exc.value.code == "EMBED_MODEL_UNAVAILABLE"

    with pytest.raises(RerankError) as rerank_exc:
        await DisabledReranker().rerank(query="q", texts=["x"])
    assert rerank_exc.value.code == "RERANK_MODEL_UNAVAILABLE"


def test_worker_builders_choose_disabled_when_url_empty_and_pass_api_key() -> None:
    empty = Settings(
        _env_file=None,
        tei_embed_url="",
        tei_embed_api_key=None,
        tei_rerank_url="",
        tei_rerank_api_key=None,
    )
    assert isinstance(build_task._build_embedder(empty), DisabledEmbedder)
    assert isinstance(test_task._build_embedder_for_test(empty), DisabledEmbedder)
    assert isinstance(retrieval_test._build_embedder_for_test(empty), DisabledEmbedder)
    assert isinstance(retrieval_test._build_reranker_for_test(empty), DisabledReranker)

    keyed = Settings(
        _env_file=None,
        tei_embed_url="http://embed.test",
        tei_embed_api_key=SecretStr("embed-key"),
        tei_rerank_url="http://rerank.test",
        tei_rerank_api_key=SecretStr("rerank-key"),
    )
    for builder in (
        build_task._build_embedder,
        test_task._build_embedder_for_test,
        retrieval_test._build_embedder_for_test,
    ):
        embedder = builder(keyed)
        assert isinstance(embedder, TEIEmbedder)
        assert embedder._api_key == "embed-key"
    reranker = retrieval_test._build_reranker_for_test(keyed)
    assert isinstance(reranker, TEIReranker)
    assert reranker._api_key == "rerank-key"


def test_build_chat_loop_uses_disabled_embedder_when_url_empty() -> None:
    loop = build_chat_loop(
        Settings(_env_file=None, tei_embed_url="", tei_embed_api_key=None),
        trace_sink=InMemoryTraceSink(),
        llm_port=None,
    )
    assert isinstance(loop._fast_loop._retriever._embedder, DisabledEmbedder)
    assert isinstance(loop._react_loop._retriever._embedder, DisabledEmbedder)


@pytest.mark.asyncio
async def test_build_task_resolves_tenant_model_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = Settings(_env_file=None, tei_embed_url="http://env-embed.test")
    resolved = Settings(
        _env_file=None,
        tei_embed_url="http://db-embed.internal:8080",
        tei_embed_api_key=SecretStr("FAKE_EMBED_KEY_1234"),
        qdrant_url="http://qdrant.test:6333",
    )
    calls: list[tuple[UUID, Settings]] = []
    captured: dict[str, Any] = {}

    async def fake_resolve(tenant_id: UUID, *, settings: Settings) -> Settings:
        calls.append((tenant_id, settings))
        return resolved

    async def fake_claim(_tid: UUID, _vid: UUID) -> tuple[Any, Any]:
        version = SimpleNamespace(
            derivation_type="normal",
            document_id=uuid4(),
            source_object_key="kb/source.md",
            mime="text/markdown",
            source_filename="source.md",
        )
        job = SimpleNamespace(id=uuid4(), attempt=1)
        return version, job

    async def fake_acl_gate(_tid: UUID, _vid: UUID) -> None:
        return None

    async def fake_load_title(_tid: UUID, _doc_id: UUID) -> str:
        return "构建文档"

    async def fake_pipeline(*_args: Any, **kwargs: Any) -> tuple[list[Any], str]:
        captured["settings"] = kwargs["settings"]
        raise build_task.BuildPipelineError("STOP_FOR_TEST", "捕获设置后停止")

    async def fake_finish(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(build_task, "get_settings", lambda: base)
    monkeypatch.setattr(build_task, "resolve_effective_settings_for_tenant", fake_resolve)
    monkeypatch.setattr(build_task, "_claim", fake_claim)
    monkeypatch.setattr(build_task, "_acl_gate_for_build", fake_acl_gate)
    monkeypatch.setattr(build_task, "build_object_store", lambda _settings: object())
    monkeypatch.setattr(build_task, "_load_doc_title", fake_load_title)
    monkeypatch.setattr(build_task, "_run_pipeline", fake_pipeline)
    monkeypatch.setattr(build_task, "_finish", fake_finish)

    tenant_id, version_id = uuid4(), uuid4()
    result = await build_task.build_kb_version({}, str(tenant_id), str(version_id))

    assert result == {"status": "failed", "error_code": "STOP_FOR_TEST"}
    assert calls == [(tenant_id, base)]
    assert captured["settings"] is resolved
    embedder = build_task._build_embedder(captured["settings"])
    assert isinstance(embedder, TEIEmbedder)
    assert embedder._base_url == "http://db-embed.internal:8080"
    assert embedder._api_key == "FAKE_EMBED_KEY_1234"


@pytest.mark.asyncio
async def test_kb_test_task_resolves_tenant_model_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = Settings(_env_file=None, tei_embed_url="http://env-embed.test")
    resolved = Settings(
        _env_file=None,
        tei_embed_url="http://db-embed.internal:8080",
        tei_embed_api_key=SecretStr("FAKE_EMBED_KEY_1234"),
        qdrant_url="http://qdrant.test:6333",
    )
    calls: list[tuple[UUID, Settings]] = []
    captured: dict[str, Any] = {}
    original_builder = test_task._build_embedder_for_test

    async def fake_resolve(tenant_id: UUID, *, settings: Settings) -> Settings:
        calls.append((tenant_id, settings))
        return resolved

    class _FakeQdrant(_FakeQdrantClient):
        pass

    async def fake_claim_test(_tid: UUID, _vid: UUID) -> tuple[Any, Any, Any]:
        run = SimpleNamespace(
            as_audiences=[],
            test_set_id=uuid4(),
            started_by=uuid4(),
        )
        return run, None, SimpleNamespace(title="测试文档")

    async def fake_finish_test(*_args: Any, **_kwargs: Any) -> None:
        return None

    def capture_builder(settings: Settings) -> Any:
        captured["settings"] = settings
        raise _Stop("stop after capturing settings")

    @asynccontextmanager
    async def fake_db_session(**_kwargs: Any) -> AsyncIterator[_FakeSession]:
        case = SimpleNamespace(
            row_no=1,
            question="问题",
            expected_chunk_ids=[],
            is_adversarial=False,
        )
        yield _FakeSession([case])

    monkeypatch.setattr(test_task, "get_settings", lambda: base)
    monkeypatch.setattr(test_task, "resolve_effective_settings_for_tenant", fake_resolve)
    monkeypatch.setattr(test_task, "_claim_test", fake_claim_test)
    monkeypatch.setattr(test_task, "db_session", fake_db_session)
    monkeypatch.setattr(test_task, "TenantScopedRepository", _FakeTestRepo)
    monkeypatch.setattr(test_task, "AsyncQdrantClient", _FakeQdrant)
    monkeypatch.setattr(test_task, "_build_embedder_for_test", capture_builder)
    monkeypatch.setattr(test_task, "_finish_test", fake_finish_test)

    tenant_id, version_id = uuid4(), uuid4()
    result = await test_task.run_kb_test({}, str(tenant_id), str(version_id))

    assert result == {"status": "test_failed", "error_code": "_Stop"}
    assert calls == [(tenant_id, base)]
    assert captured["settings"] is resolved
    embedder = original_builder(captured["settings"])
    assert isinstance(embedder, TEIEmbedder)
    assert embedder._base_url == "http://db-embed.internal:8080"
    assert embedder._api_key == "FAKE_EMBED_KEY_1234"


@pytest.mark.asyncio
async def test_retrieval_test_resolves_tenant_model_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = Settings(_env_file=None, tei_embed_url="http://env-embed.test")
    resolved = Settings(
        _env_file=None,
        tei_embed_url="http://db-embed.internal:8080",
        tei_embed_api_key=SecretStr("FAKE_EMBED_KEY_1234"),
        tei_rerank_url="http://db-rerank.internal:8080",
        tei_rerank_api_key=SecretStr("FAKE_RERANK_KEY_1234"),
        qdrant_url="http://qdrant.test:6333",
    )
    calls: list[tuple[UUID, Settings]] = []
    captured: dict[str, Any] = {}
    original_embed_builder = retrieval_test._build_embedder_for_test
    original_rerank_builder = retrieval_test._build_reranker_for_test

    async def fake_resolve(tenant_id: UUID, *, settings: Settings) -> Settings:
        calls.append((tenant_id, settings))
        return resolved

    def capture_builder(settings: Settings) -> Any:
        captured["settings"] = settings
        raise _Stop("stop after capturing settings")

    async def fake_append_audit(*_args: Any, **_kwargs: Any) -> None:
        return None

    @asynccontextmanager
    async def fake_db_session(**_kwargs: Any) -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace()

    monkeypatch.setattr(retrieval_test, "get_settings", lambda: base)
    monkeypatch.setattr(
        retrieval_test, "resolve_effective_settings_for_tenant", fake_resolve
    )
    monkeypatch.setattr(retrieval_test, "db_session", fake_db_session)
    monkeypatch.setattr(retrieval_test, "TenantScopedRepository", _FakeRetrievalRepo)
    monkeypatch.setattr(retrieval_test, "AsyncQdrantClient", _FakeQdrantClient)
    monkeypatch.setattr(retrieval_test, "_build_embedder_for_test", capture_builder)
    monkeypatch.setattr("app.audit.writer.append_audit", fake_append_audit)

    tenant_id, version_id = uuid4(), uuid4()
    with pytest.raises(_Stop):
        await retrieval_test.run_retrieval_test(
            tenant_id=tenant_id,
            scope=cast(DataScopeContext, ScopeBypass(reason="测试")),
            operator_user_id=uuid4(),
            version_id=version_id,
            query="问题",
            ignore_acl=True,
        )

    assert calls == [(tenant_id, base)]
    assert captured["settings"] is resolved
    embedder = original_embed_builder(captured["settings"])
    assert isinstance(embedder, TEIEmbedder)
    assert embedder._base_url == "http://db-embed.internal:8080"
    assert embedder._api_key == "FAKE_EMBED_KEY_1234"
    reranker = original_rerank_builder(captured["settings"])
    assert isinstance(reranker, TEIReranker)
    assert reranker._base_url == "http://db-rerank.internal:8080"
    assert reranker._api_key == "FAKE_RERANK_KEY_1234"