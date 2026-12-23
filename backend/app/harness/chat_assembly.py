"""chat 编排装配（M4-AI01b 步 5 + M4-AI01c 步 5；use-site 构造先例）。"""

from app.config import Settings
from app.harness.audit_db import DbAuditSink
from app.harness.guard_events_db import GuardEventsDbSink
from app.harness.llm import LlmPort
from app.harness.loop import FastPathLoop
from app.harness.orchestrator import ChatOrchestrator
from app.harness.persistence import TenantScopePersister
from app.harness.prompt_loading import build_default_registry
from app.harness.react_loop import ReactLoop
from app.harness.ref_semantics import RefSemanticChecker
from app.harness.router import LlmRouter
from app.harness.trace import TraceSink
from app.kb.chat_retrieval import ChatRetriever
from app.kb.embedding import DisabledEmbedder, EmbeddingPort, TEIEmbedder


def build_chat_loop(
    settings: Settings, *, trace_sink: TraceSink, llm_port: LlmPort | None,
    router_prompt_version: str = "v5",
) -> ChatOrchestrator:
    """按 Settings 构建统一对话编排器（create_app 缺省装配入口）。

    - 检索器：TEI 查询向量化 + Qdrant fan-out（`kb_chat_top_k` 最终引用）；
    - prompt：Git 版本化模板注册表（缺文件启动即失败——ADR-008）；
    - 审计：DbAuditSink（append 缓冲 + 回合收尾 flush 落库）；
    - LLM：未配置（None）时对话走 `LLM_NOT_CONFIGURED` 兜底（AI-01a D6 口径）；
    - 编排：路由 → 分派快路径（AI-01b）/ReAct（AI-01c），预算 Settings 化。
    """

    embedder: EmbeddingPort
    if settings.tei_embed_url.strip():
        embedder = TEIEmbedder(
            base_url=settings.tei_embed_url,
            timeout_seconds=settings.tei_embed_timeout_seconds,
            batch_size=settings.kb_embed_batch_size,
            api_key=(
                settings.tei_embed_api_key.get_secret_value()
                if settings.tei_embed_api_key is not None
                else None
            ),
        )
    else:
        embedder = DisabledEmbedder()
    retriever = ChatRetriever(
        embedder=embedder,
        qdrant_url=settings.qdrant_url,
        top_k=settings.kb_chat_top_k,
        fusion=settings.kb_chat_fusion,
        fusion_pool=settings.kb_chat_fusion_pool,
        dense_weight=settings.kb_chat_dense_weight,
        sparse_weight=settings.kb_chat_sparse_weight,
    )
    registry = build_default_registry()
    audit_sink = DbAuditSink(actor_realm="tenant")
    guard_events_sink = GuardEventsDbSink()
    # 引用语义校验（M4-AI04）：两条路径同一 checker（同 embedder 同阈值——A5）
    ref_checker = RefSemanticChecker(
        embedder=embedder,
        min_similarity=settings.kb_ref_min_similarity,
    )
    fast_loop = FastPathLoop(
        llm_port=llm_port,
        retriever=retriever,
        prompt_registry=registry,
        prompt_version=settings.kb_qa_prompt_version,
        trace_sink=trace_sink,
        audit_sink=audit_sink,
        guard_events_sink=guard_events_sink,
        ref_checker=ref_checker,
        turn_timeout_s=settings.llm_turn_timeout_seconds,
    )
    react_loop = ReactLoop(
        llm_port=llm_port,
        retriever=retriever,
        prompt_registry=registry,
        prompt_version=settings.react_prompt_version,
        trace_sink=trace_sink,
        audit_sink=audit_sink,
        guard_events_sink=guard_events_sink,
        ref_checker=ref_checker,
        turn_timeout_s=settings.llm_turn_timeout_seconds,
        max_decisions=settings.react_max_model_decisions,
        max_tool_calls=settings.react_max_tool_calls,
        max_retrievals=settings.react_max_retrievals,
        token_budget=settings.react_token_budget,
    )
    router = LlmRouter(llm_port=llm_port, prompt_registry=registry, prompt_version=router_prompt_version)
    return ChatOrchestrator(
        router=router,
        fast_loop=fast_loop,
        react_loop=react_loop,
        guard_events_sink=guard_events_sink,
        trace_sink=trace_sink,
        scope_persister=TenantScopePersister(),
    )
