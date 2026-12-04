"""chat 侧检索服务（M4-AI01b 快路径 RETRIEVE；AI-10 消费 KB-09B 检索面）。

职责（简报 `docs/design-briefs/M4-AI01b-fast-path-loop.md` 卡 3/4）：

- **活跃版本发现**：租户内 `kb_publish_aliases` × 文档 `PUBLISHED` 态 → 待检索
  collection 列表（D4：全表一次发现，避免 N+1）；
- **人群解析 fail-closed**（AI-10）：`resolve_audience_tokens` 异常/空集 → 返回
  空结果且**不发 Qdrant 查询**（空 Filter 匹配全部点，绝不能下发）；
- **多版本 fan-out**：每版本一个 collection，并行检索后跨 collection 全局归并。
  默认 `global_raw`（TD-422/433/353）：每 collection 分两路 dense-only / sparse-only
  查询，用**跨集合可比的原始 dense 余弦分**做全局主键、sparse 集合内归一后作小权重；
  旧 `legacy_rrf`（每 collection 内 RRF 后按融合分全局归并）保留为回滚开关——
  RRF 分只在各自候选池内可比，跨 collection 归并会让无关小集合的头名挤掉相关块。
  tie-break chunk_id 升序钉确定性（TD-P4）；
- **证据文本 PG 回查**：payload 只有 `text_hash`，文本在 `kb_chunks.text`；回查
  即引用存在性校验（索引在、库行不在的块直接丢弃）。

可见性口径：发布中的知识库对全租户可见，可见性由**人群 token**治理（ACL），
不经操作者 RBAC 数据范围过滤——因此 PG 读取用租户定域仓储 + `ScopeBypass`
显式留痕（与 KB-06A 管理端「版本 scope 过滤 + 分块 bypass」纪律不冲突：那是
B 端按版本管理读，这里是 C 端按发布面读）。检索基础设施故障聚合上报：单个
collection 失败跳过（记 warning，码不透传细节），全部失败才抛错。
"""

import asyncio
import logging
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from qdrant_client import AsyncQdrantClient
from qdrant_client import models as qmodels

from app.db.models.kb import KbChunk, KbDocument, KbPublishAlias
from app.db.repository import ScopeBypass, TenantScopedRepository
from app.db.session import db_session
from app.kb.audience import resolve_audience_tokens
from app.kb.audience_source import RepositoryAudienceSource
from app.kb.embedding import (
    EmbeddingError,
    EmbeddingPort,
    SparseVector,
    embed_input_text,
    version_sparse_weights,
)
from app.kb.indexer import (
    acl_query_filter,
    collection_name,
    search_dense,
    search_points,
    search_sparse,
)

logger = logging.getLogger(__name__)

_REASON_PUBLISHED = "chat 检索：发布中知识库按人群 token 治理可见性，不经操作者数据范围"
_REASON_CHUNK = "chat 检索：证据文本按版本归属读取（发布版本经人群 token 过滤）"


class ChatRetrievalError(Exception):
    """chat 检索失败；只携带内部错误码（loop 层映射安全话术，不透传细节）。"""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class ChatEvidence:
    """一条证据：检索元数据 + PG 回查文本（citation 事件与 GENERATE 上下文的单一事实源）。"""

    chunk_id: str
    score: float
    text: str
    doc_title: str
    section_path: str | None
    page_start: int | None
    page_end: int | None
    chunk_type: str
    version_id: str


def merge_hits(hits: Sequence[dict[str, Any]], *, top_k: int) -> list[dict[str, Any]]:
    """`legacy_rrf` 回滚路径的跨 collection 归并：分数降序 + chunk_id 升序 → 截 top_k。

    **注意**：这里直接比较各命中自带的 `score`。只有 `legacy_rrf`（每 collection
    内 RRF 分）与「单 collection」场景才可直接比较；多 collection 下 RRF 分只在
    各自候选池内可比，跨集合直接比较就是 TD-422/433/353 的根因。默认路径改用
    `fuse_global_raw`（跨集合原始分融合）。Qdrant 同分返回序不稳（KB-07A 实测），
    统一 app 侧 tie-break 钉确定性。
    """

    return sorted(
        hits, key=lambda hit: (-float(str(hit["score"])), str(hit["chunk_id"]))
    )[:top_k]


def _minmax_span(values: Sequence[float]) -> float:
    """一组分数的极差（空集/单值 → 0，调用方按「全 1.0」退化处理）。"""

    if not values:
        return 0.0
    return max(values) - min(values)


def fuse_global_raw(
    dense_by_collection: Sequence[Sequence[dict[str, Any]]],
    sparse_by_collection: Sequence[Sequence[dict[str, Any]]],
    *,
    top_k: int,
    dense_weight: float,
    sparse_weight: float,
) -> list[dict[str, Any]]:
    """跨 collection 全局原始分融合（方案 A，TD-422/433/353）。

    - **dense**：全池原始余弦分做**全局** min-max 到 [0,1]——余弦分同一 BGE-M3
      模型跨 collection 天然可比，作为全局主键，避免「集合内归一 1.0」虚高；
    - **sparse**：BM25 分只在各自 collection 内可比（IDF 按版本语料），先做
      **集合内** min-max 到 [0,1]，再乘权重；
    - 融合分 `S = w_dense * norm_dense + w_sparse * norm_sparse`，降序 + chunk_id
      升序 tie-break，截 top_k。`w_sparse=0` 退化为纯全局 dense 序（方案 C）。

    返回 `[{"chunk_id", "score", "payload"}]`；payload 取首个携带者（dense 优先），
    缺省 `{}`（下游 `load_texts` 用 payload 取标题/章节，缺省也不崩）。
    """

    dense_values = [float(h["score"]) for col in dense_by_collection for h in col]
    dense_span = _minmax_span(dense_values)
    dense_lo = min(dense_values) if dense_values else 0.0

    norm_dense: dict[str, float] = {}
    norm_sparse: dict[str, float] = {}
    payload_by_chunk: dict[str, dict[str, Any]] = {}

    for col in dense_by_collection:
        for hit in col:
            chunk_id = str(hit["chunk_id"])
            raw = float(hit["score"])
            # 全池极差为 0（只有一个候选或全同分）时统一记 1.0，保留命中而非清零
            norm_dense[chunk_id] = 1.0 if dense_span <= 0 else (raw - dense_lo) / dense_span
            payload_by_chunk.setdefault(chunk_id, hit.get("payload") or {})

    for col in sparse_by_collection:
        values = [float(hit["score"]) for hit in col]
        span = _minmax_span(values)
        lo = min(values) if values else 0.0
        for hit in col:
            chunk_id = str(hit["chunk_id"])
            raw = float(hit["score"])
            norm = 1.0 if span <= 0 else (raw - lo) / span
            if norm > norm_sparse.get(chunk_id, 0.0):
                norm_sparse[chunk_id] = norm
            payload_by_chunk.setdefault(chunk_id, hit.get("payload") or {})

    fused: list[dict[str, Any]] = []
    for chunk_id in set(norm_dense) | set(norm_sparse):
        score = (
            dense_weight * norm_dense.get(chunk_id, 0.0)
            + sparse_weight * norm_sparse.get(chunk_id, 0.0)
        )
        # 只丢弃「纯 sparse 且融合分为 0」的候选：`w_sparse=0` 时即方案 C 纯 dense；
        # 其余权重下避免集合内 min-max 为 0 的弱 sparse 命中补进 top_k 尾部。
        # dense 候选即使归一为 0 也保留（它是真实向量命中，不能因极差丢失）。
        if score <= 0.0 and chunk_id not in norm_dense:
            continue
        fused.append(
            {
                "chunk_id": chunk_id,
                "score": score,
                "payload": payload_by_chunk.get(chunk_id, {}),
            }
        )
    fused.sort(key=lambda hit: (-hit["score"], hit["chunk_id"]))
    return fused[:top_k]


class ChatRetriever:
    """快路径检索器（use-site 构造；端口注入与 AI-01a LlmPort 同款纪律）。

    参数:
        embedder: 查询向量化端口（dense）；sparse 与索引侧同款函数本地计算。
        qdrant_url: Qdrant 地址；未配置时检索抛 `QDRANT_UNAVAILABLE`。
        top_k: 全局归并后的最终引用条数（Settings `kb_chat_top_k`）。
        fusion: `global_raw`（默认，跨集合原始分融合）或 `legacy_rrf`（回滚）。
        fusion_pool: 每 collection 单路候选池（实际取 max(top_k*2, 本值)）。
        dense_weight / sparse_weight: `global_raw` 融合权重（和为 1，dense 主导）。
        client: 测试注入的 Qdrant 客户端（缺省按 url 构建并自行关闭）。
    """

    def __init__(
        self,
        *,
        embedder: EmbeddingPort,
        qdrant_url: str | None,
        top_k: int = 5,
        fusion: str = "global_raw",
        fusion_pool: int = 20,
        dense_weight: float = 0.7,
        sparse_weight: float = 0.3,
        client: AsyncQdrantClient | None = None,
    ) -> None:
        self._embedder = embedder
        self._qdrant_url = qdrant_url
        self._top_k = top_k
        self._fusion = fusion
        self._fusion_pool = fusion_pool
        self._dense_weight = dense_weight
        self._sparse_weight = sparse_weight
        self._client = client

    async def search_hits(
        self, *, tenant_id: UUID, user_id: UUID, query: str
    ) -> list[dict[str, Any]]:
        """检索命中元数据（`kb.search` 工具面；不含证据文本——卡 3-A）。

        空集语义统一为「零命中」（发现为空/人群空集/无召回都返回 `[]`，
        调用方走兜底话术，不区分原因——不提示「存在但无权」）。
        """

        version_ids = await self._active_version_ids(tenant_id)
        if not version_ids:
            return []
        tokens = await self._resolve_tokens(tenant_id=tenant_id, user_id=user_id)
        if not tokens:
            return []
        dense = await self._embed_query(query)
        sparse = version_sparse_weights([query])[0]
        return await self._fanout(
            tenant_id, version_ids, dense=dense[0], sparse=sparse, tokens=tokens
        )

    async def _active_version_ids(self, tenant_id: UUID) -> list[UUID]:
        """活跃发布版本：alias 全表 × 文档 PUBLISHED（D4，两次查询避免跨模型 join）。"""

        async with db_session(tenant_id=tenant_id) as session:
            alias_repo = TenantScopedRepository(
                session, KbPublishAlias, tenant_id, scope=ScopeBypass(reason=_REASON_PUBLISHED)
            )
            alias_rows = (await session.execute(alias_repo.base_query())).scalars().all()
            if not alias_rows:
                return []
            doc_repo = TenantScopedRepository(
                session, KbDocument, tenant_id, scope=ScopeBypass(reason=_REASON_PUBLISHED)
            )
            doc_ids = {row.document_id for row in alias_rows}
            docs = (
                (
                    await session.execute(
                        doc_repo.base_query().where(
                            KbDocument.id.in_(doc_ids), KbDocument.status == "PUBLISHED"
                        )
                    )
                )
                .scalars()
                .all()
            )
            published_doc_ids = {doc.id for doc in docs}
            return [
                row.version_id for row in alias_rows if row.document_id in published_doc_ids
            ]

    async def _resolve_tokens(self, *, tenant_id: UUID, user_id: UUID) -> list[str]:
        """人群 token 解析（KB-09B）：异常一律 fail-closed 空集（不召回不引用不提示存在）。"""

        async with db_session(tenant_id=tenant_id) as session:
            source = RepositoryAudienceSource(session, tenant_id)
            try:
                return await resolve_audience_tokens(source, user_id)
            except Exception as exc:  # noqa: BLE001——解析异常=空集，细节只进日志
                logger.warning(
                    "chat 人群解析失败（fail-closed 空集）：%s.%s",
                    type(exc).__module__,
                    type(exc).__name__,
                )
                return []

    async def _embed_query(self, query: str) -> list[list[float]]:
        """查询向量化：dense 前缀无文档上下文（空 title → 纯查询文本）；sparse 本地同款函数。"""

        try:
            return await self._embedder.embed(
                [embed_input_text(document_title="", section_path=None, chunk_text=query)]
            )
        except EmbeddingError as exc:
            raise ChatRetrievalError("CHAT_EMBED_FAILED") from exc

    async def _fanout(
        self,
        tenant_id: UUID,
        version_ids: Sequence[UUID],
        *,
        dense: list[float],
        sparse: SparseVector,
        tokens: list[str],
    ) -> list[dict[str, Any]]:
        """多 collection 并行检索 → 全局融合 → 截 top_k。

        单个 collection 失败跳过（记 warning，码不透传细节）；全部失败才抛
        `CHAT_SEARCH_FAILED`——健康集合的部分结果仍可服务（诚实降级）。
        `fusion=legacy_rrf` 走旧「每 collection 内 RRF 后全局归并」路径（回滚开关）。
        """

        client = self._client
        owns_client = False
        if client is None:
            if not self._qdrant_url:
                raise ChatRetrievalError("QDRANT_UNAVAILABLE")
            client = AsyncQdrantClient(url=self._qdrant_url)
            owns_client = True
        query_filter = acl_query_filter(tokens)
        pool = max(self._top_k * 2, self._fusion_pool)
        try:
            if self._fusion == "legacy_rrf":
                ok = await self._gather_ok(
                    [
                        self._search_one_fused(
                            client, tenant_id, version_id, dense=dense, sparse=sparse,
                            query_filter=query_filter,
                        )
                        for version_id in version_ids
                    ]
                )
                if not ok:
                    raise ChatRetrievalError("CHAT_SEARCH_FAILED")
                return merge_hits(
                    [hit for hits in ok for hit in hits], top_k=self._top_k
                )
            per_collection = await self._gather_ok(
                [
                    self._search_one_two_path(
                        client, tenant_id, version_id, dense=dense, sparse=sparse,
                        query_filter=query_filter, limit=pool,
                    )
                    for version_id in version_ids
                ]
            )
        finally:
            if owns_client:
                await client.close()
        if not per_collection:
            raise ChatRetrievalError("CHAT_SEARCH_FAILED")
        dense_by_collection = [dense_hits for dense_hits, _ in per_collection]
        sparse_by_collection = [sparse_hits for _, sparse_hits in per_collection]
        return fuse_global_raw(
            dense_by_collection,
            sparse_by_collection,
            top_k=self._top_k,
            dense_weight=self._dense_weight,
            sparse_weight=self._sparse_weight,
        )

    async def _gather_ok(
        self, coros: Sequence[Awaitable[Any]]
    ) -> list[Any]:
        """并行执行并丢弃失败项（记 warning）；返回成功结果列表。

        只在 collection 粒度聚合成败：单个 collection 的任一路失败即整条跳过
        （诚实降级，不混入半个集合的偏差候选）。
        """

        results = await asyncio.gather(*coros, return_exceptions=True)
        ok = [result for result in results if not isinstance(result, BaseException)]
        failed = len(results) - len(ok)
        if failed:
            logger.warning("chat 检索部分 collection 失败：failed=%s ok=%s", failed, len(ok))
        return ok

    async def _search_one_fused(
        self,
        client: AsyncQdrantClient,
        tenant_id: UUID,
        version_id: UUID,
        *,
        dense: list[float],
        sparse: SparseVector,
        query_filter: qmodels.Filter | None,
    ) -> list[dict[str, Any]]:
        """legacy_rrf：单版本 collection 内融合检索（ACL filter 下沉，KB-09B 口径）。"""

        from app.kb.indexer import IndexError_

        collection = collection_name(tenant_id, version_id)
        try:
            return await search_points(
                client,
                collection=collection,
                dense=dense,
                sparse=sparse,
                top_k=self._top_k,
                query_filter=query_filter,
            )
        except IndexError_ as exc:
            raise ChatRetrievalError("CHAT_SEARCH_FAILED") from exc

    async def _search_one_two_path(
        self,
        client: AsyncQdrantClient,
        tenant_id: UUID,
        version_id: UUID,
        *,
        dense: list[float],
        sparse: SparseVector,
        query_filter: qmodels.Filter | None,
        limit: int,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """global_raw：单版本 collection 并行 dense-only + sparse-only（同一 ACL filter）。

        返回 `(dense_hits, sparse_hits)`，两路都带 payload（下游取标题/章节）。
        """

        collection = collection_name(tenant_id, version_id)
        # `return_exceptions=True`：任一路失败后仍等待兄弟任务收尾，避免孤儿协程在
        # client 关闭后才抛 "Task exception was never retrieved" 覆盖真实失败原因。
        raw_results: list[Any] = list(
            await asyncio.gather(
                search_dense(
                    client,
                    collection=collection,
                    dense=dense,
                    limit=limit,
                    query_filter=query_filter,
                    with_payload=True,
                ),
                search_sparse(
                    client,
                    collection=collection,
                    sparse=sparse,
                    limit=limit,
                    query_filter=query_filter,
                    with_payload=True,
                ),
                return_exceptions=True,
            )
        )
        dense_hits, sparse_hits = raw_results
        if isinstance(dense_hits, BaseException) or isinstance(sparse_hits, BaseException):
            raise ChatRetrievalError("CHAT_SEARCH_FAILED")
        return dense_hits, sparse_hits

    async def load_texts(
        self, tenant_id: UUID, hits: Sequence[dict[str, Any]]
    ) -> list[ChatEvidence]:
        """证据文本回查（`kb_chunks.text`；编排器直调，非工具面——卡 3-A）。

        索引在、库行不在的块直接丢弃（回查即引用存在性校验），不产出幽灵引用。
        """

        if not hits:
            return []
        chunk_ids = [UUID(str(hit["chunk_id"])) for hit in hits]
        async with db_session(tenant_id=tenant_id) as session:
            repo = TenantScopedRepository(
                session, KbChunk, tenant_id, scope=ScopeBypass(reason=_REASON_CHUNK)
            )
            rows = (
                (await session.execute(repo.base_query().where(KbChunk.id.in_(chunk_ids))))
                .scalars()
                .all()
            )
            by_id = {str(row.id): row for row in rows}
            evidence: list[ChatEvidence] = []
            for hit in hits:
                row = by_id.get(str(hit["chunk_id"]))
                if row is None:
                    logger.warning("chat 证据回查缺行（丢弃）：chunk=%s", hit["chunk_id"])
                    continue
                payload = hit["payload"] if isinstance(hit["payload"], dict) else {}
                evidence.append(
                    ChatEvidence(
                        chunk_id=str(hit["chunk_id"]),
                        score=float(str(hit["score"])),
                        text=row.text,
                        doc_title=str(payload.get("doc_title") or ""),
                        section_path=payload.get("section_path"),
                        page_start=payload.get("page_start"),
                        page_end=payload.get("page_end"),
                        chunk_type=str(payload.get("chunk_type") or "text"),
                        version_id=str(payload.get("version_id") or ""),
                    )
                )
            return evidence
