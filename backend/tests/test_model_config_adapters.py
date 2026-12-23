"""M6-SAAS-01A 模型适配器接线：TEI Authorization、Disabled 端口与装配函数选择。"""

from __future__ import annotations

import httpx
import pytest
from pydantic import SecretStr

from app.config import Settings
from app.harness.chat_assembly import build_chat_loop
from app.harness.trace import InMemoryTraceSink
from app.kb import build_task, retrieval_test, test_task
from app.kb.embedding import DisabledEmbedder, EmbeddingError, TEIEmbedder
from app.kb.rerank import DisabledReranker, RerankError, TEIReranker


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