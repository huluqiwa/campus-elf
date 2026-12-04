"""chat 侧检索服务纯函数校验（M4-AI01b 步 1 单元层）。

跨 collection 归并的确定性序（分数降序 + chunk_id 升序 tie-break，简报 TD-P4）
与 top_k 截断；错误码分类。编排层（发现/解析/fan-out/回查）需真实 PG+Qdrant，
见 tests/integration/test_kb_chat_retrieval.py。
"""

import pytest

from app.kb.chat_retrieval import (
    ChatEvidence,
    ChatRetrievalError,
    fuse_global_raw,
    merge_hits,
)


def hit(chunk_id: str, score: float) -> dict[str, object]:
    """构造检索命中（形状对齐 `search_points` 回包）。"""

    return {"chunk_id": chunk_id, "score": score, "payload": {"doc_title": "t"}}


def test_merge_hits_orders_by_score_desc() -> None:
    """多 collection 归并：分数降序。"""

    merged = merge_hits(
        [hit("a", 0.03), hit("b", 0.06), hit("c", 0.05)],
        top_k=10,
    )
    assert [item["chunk_id"] for item in merged] == ["b", "c", "a"]


def test_merge_hits_tie_break_by_chunk_id_asc() -> None:
    """同分 tie-break：chunk_id 升序（跨 collection 并发返回序不影响结果）。"""

    merged = merge_hits(
        [hit("b", 0.05), hit("a", 0.05), hit("c", 0.05)],
        top_k=10,
    )
    assert [item["chunk_id"] for item in merged] == ["a", "b", "c"]


def test_merge_hits_trims_to_top_k() -> None:
    """归并后截 top_k。"""

    merged = merge_hits(
        [hit(f"c{i}", 0.1 - i * 0.01) for i in range(8)],
        top_k=5,
    )
    assert len(merged) == 5


def test_chat_evidence_is_frozen() -> None:
    """证据对象不可变（frozen dataclass）。"""

    evidence = ChatEvidence(
        chunk_id="c1",
        score=0.5,
        text="内容",
        doc_title="校历",
        section_path=None,
        page_start=1,
        page_end=2,
        chunk_type="text",
        version_id="v1",
    )
    from dataclasses import FrozenInstanceError

    with pytest.raises(FrozenInstanceError):
        evidence.text = "改动"  # type: ignore[misc]


def test_chat_retrieval_error_carries_code_only() -> None:
    """错误只携带内部码（文本不透传细节——loop 层映射安全话术）。"""

    error = ChatRetrievalError("CHAT_SEARCH_FAILED")
    assert error.code == "CHAT_SEARCH_FAILED"
    assert str(error) == "CHAT_SEARCH_FAILED"


def test_global_raw_fusion_beats_collection_local_rrf_inflation() -> None:
    """复现 kb_qa-001 根因（TD-422/433/353）：无关小集合头名不能压过相关块。

    `legacy_rrf` 直接比各集合内 RRF 分（无关集合头名 ≈1.0、相关集合第 2 ≈0.83）
    会把无关块排第一；`global_raw` 用跨集合可比的原始 dense 分，把「申请条件」
    （good）与「申请材料」（material）都排到无关头名（c1）之前。
    """

    irrelevant_dense = [hit("c1", 0.55)]
    relevant_dense = [hit("good", 0.7628), hit("material", 0.7322)]
    irrelevant_sparse = [hit("c1", 9.0)]
    relevant_sparse = [hit("material", 5.0)]

    legacy = merge_hits(
        [hit("c1", 1.0), hit("good", 0.8333), hit("material", 0.8333)], top_k=3
    )
    assert legacy[0]["chunk_id"] == "c1"  # 旧路径：无关头名第一（这正是要修的）

    fused = fuse_global_raw(
        [irrelevant_dense, relevant_dense],
        [irrelevant_sparse, relevant_sparse],
        top_k=3,
        dense_weight=0.7,
        sparse_weight=0.3,
    )
    ids = [item["chunk_id"] for item in fused]
    assert "good" in ids and "material" in ids
    assert ids.index("good") < ids.index("c1")
    assert ids.index("material") < ids.index("c1")


def test_fuse_global_raw_includes_sparse_only_candidate() -> None:
    """sparse-only 候选也能进结果（词面命中补充），dense 命中分更高排前。"""

    fused = fuse_global_raw(
        [[hit("a", 0.9)], []],
        [[hit("a", 1.0)], [hit("b", 0.8)]],
        top_k=5,
        dense_weight=0.7,
        sparse_weight=0.3,
    )
    ids = [item["chunk_id"] for item in fused]
    assert set(ids) == {"a", "b"}
    assert fused[0]["chunk_id"] == "a"


def test_fuse_global_raw_zero_sparse_weight_degrades_to_dense() -> None:
    """`w_sparse=0` 退化为纯全局 dense 序（方案 C）。"""

    fused = fuse_global_raw(
        [[hit("x", 0.2)], [hit("y", 0.8)]],
        [],
        top_k=5,
        dense_weight=1.0,
        sparse_weight=0.0,
    )
    assert [item["chunk_id"] for item in fused] == ["y", "x"]
    assert fused[0]["score"] == 1.0


def test_fuse_global_raw_zero_sparse_weight_drops_sparse_only_candidates() -> None:
    """`w_sparse=0` 时纯 sparse 候选融合分为 0，不应残留进结果（审查 Minor #2）。

    仅纯 dense 命中应保留；只有 sparse 命中、无 dense 命中的块不得补进尾部。
    """

    fused = fuse_global_raw(
        [[hit("dense_only", 0.42)]],
        [[hit("dense_only", 2.0)], [hit("sparse_only", 5.0)]],
        top_k=5,
        dense_weight=1.0,
        sparse_weight=0.0,
    )
    assert [item["chunk_id"] for item in fused] == ["dense_only"]


def test_fuse_global_raw_tie_break_by_chunk_id_asc() -> None:
    """同分 tie-break：chunk_id 升序（并发返回序不影响确定性）。"""

    fused = fuse_global_raw(
        [[hit("b", 0.5), hit("a", 0.5), hit("c", 0.5)]],
        [],
        top_k=3,
        dense_weight=1.0,
        sparse_weight=0.0,
    )
    assert [item["chunk_id"] for item in fused] == ["a", "b", "c"]


def test_fuse_global_raw_preserves_payload_for_text_lookup() -> None:
    """payload（doc_title/section_path）透传，供下游 `load_texts` 取元数据。"""

    fused = fuse_global_raw(
        [[{"chunk_id": "a", "score": 0.9, "payload": {"doc_title": "校历"}}]],
        [],
        top_k=1,
        dense_weight=1.0,
        sparse_weight=0.0,
    )
    assert fused[0]["payload"] == {"doc_title": "校历"}


def test_fuse_global_raw_empty_input_returns_empty() -> None:
    """无任何命中 → 空结果（不抛错；fan-out 层决定是否全失败抛错）。"""

    assert (
        fuse_global_raw([], [], top_k=5, dense_weight=0.7, sparse_weight=0.3) == []
    )
