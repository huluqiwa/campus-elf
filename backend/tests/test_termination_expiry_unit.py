"""M5-DEL-05 到期匿名化纯逻辑单元测试（不依赖 PG/Redis/对象存储）。"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from app.termination import expiry as expiry_module
from app.termination.expiry import (
    BACKUP_RETENTION_DAYS,
    COUNT_KEYS,
    DELETION_SCOPE_POLICY,
    DELETION_SCOPE_SCHEMA_VERSION,
    anon_subject_no,
    backup_expiry_at,
    build_deletion_evidence,
    build_deletion_scope,
    canonical_json_bytes,
    compute_scope_hash,
    evidence_object_key,
    process_due_account_terminations,
)

TENANT_ID = UUID("11111111-1111-4111-8111-111111111111")
REQUEST_ID = UUID("22222222-2222-4222-8222-222222222222")
SUBJECT_ID = UUID("abcdef12-3456-4789-8abc-def012345678")


def test_canonical_json_is_key_sorted_compact_utf8() -> None:
    """规范 JSON：键排序、紧凑分隔、中文不转义。"""

    encoded = canonical_json_bytes({"b": 1, "a": "已注销用户"})
    assert encoded == '{"a":"已注销用户","b":1}'.encode()


def test_scope_hash_recomputable_and_scope_has_no_pii() -> None:
    """同一范围 JSON 哈希稳定可复算；scope 仅含策略/计数/行为/留存表，不含旧 PII。"""

    counts = {key: 0 for key in COUNT_KEYS}
    counts["users_anonymized"] = 1
    counts["leave_requests_redacted"] = 2
    scope = build_deletion_scope(counts)

    assert scope["schema_version"] == DELETION_SCOPE_SCHEMA_VERSION
    assert scope["policy"] == DELETION_SCOPE_POLICY == "A5"
    assert set(scope) == {"schema_version", "policy", "counts", "actions", "retained"}
    assert set(scope["counts"]) == set(COUNT_KEYS)
    assert scope["counts"]["users_anonymized"] == 1
    assert scope["counts"]["leave_requests_redacted"] == 2
    assert scope["counts"]["refresh_tokens_revoked"] == 0
    assert "messages" in scope["retained"] and "audit_logs" in scope["retained"]

    scope_hash = compute_scope_hash(scope)
    assert len(scope_hash) == 64
    assert scope_hash == compute_scope_hash(build_deletion_scope(counts))

    text = canonical_json_bytes(scope).decode("utf-8")
    for forbidden in ("old-login", "old@example.test", "张三", "旧正文", "私人理由"):
        assert forbidden not in text


def test_backup_expiry_is_exactly_180_days() -> None:
    generated = datetime(2026, 12, 20, 8, 30, tzinfo=UTC)
    expiry = backup_expiry_at(generated)
    assert BACKUP_RETENTION_DAYS == 180
    assert expiry - generated == timedelta(days=180)


def test_evidence_object_key_and_payload_has_no_old_pii() -> None:
    scope = build_deletion_scope({"users_anonymized": 1})
    generated = datetime(2026, 12, 20, 8, 30, tzinfo=UTC)
    expiry = backup_expiry_at(generated)
    scope_hash = compute_scope_hash(scope)
    evidence = build_deletion_evidence(
        scope,
        scope_hash=scope_hash,
        generated_at=generated,
        backup_expiry_at=expiry,
        request_id=REQUEST_ID,
        tenant_id=TENANT_ID,
    )

    key = evidence_object_key(TENANT_ID, REQUEST_ID)
    assert key == (
        f"account-termination/{TENANT_ID}/{REQUEST_ID}/deletion-proof.json"
    )
    assert len(key) <= 300
    assert evidence["scope_hash"] == scope_hash
    assert evidence["generated_at"].startswith("2026-12-20T08:30:00")
    assert evidence["backup_expiry_at"].startswith("2027-06-18T08:30:00")
    assert evidence["request_id"] == str(REQUEST_ID)
    assert evidence["tenant_id"] == str(TENANT_ID)
    # 对象体与范围 JSON 一致可复算：剔除附加字段后哈希等于 scope_hash
    recomputed = {
        k: v
        for k, v in evidence.items()
        if k
        not in {
            "scope_hash",
            "generated_at",
            "backup_expiry_at",
            "request_id",
            "tenant_id",
        }
    }
    assert compute_scope_hash(recomputed) == scope_hash

    text = canonical_json_bytes(evidence).decode("utf-8")
    for forbidden in ("old-login", "old@example.test", "张三", "旧正文", "私人理由"):
        assert forbidden not in text


def test_anon_subject_no_uses_uuid_prefix() -> None:
    value = anon_subject_no(SUBJECT_ID)
    assert value == "ANON-abcdef123456"
    assert len(value) <= 32


@pytest.mark.asyncio
async def test_process_due_with_empty_tenant_list_returns_zero() -> None:
    """无租户时不访问数据库/对象存储，返回零计数。"""

    class _NeverStore:
        async def put(self, key: str, data: bytes, content_type: str) -> None:
            raise AssertionError("不应访问对象存储")

        async def get(self, key: str) -> bytes:
            raise AssertionError("不应访问对象存储")

        async def copy(self, source_key: str, dest_key: str) -> None:
            raise AssertionError("不应访问对象存储")

        async def delete(self, key: str) -> None:
            raise AssertionError("不应访问对象存储")

    result = await process_due_account_terminations(store=_NeverStore(), tenant_ids=[])
    assert result == {
        "tenants": 0,
        "candidates": 0,
        "processed": 0,
        "skipped": 0,
        "failed": 0,
    }


@pytest.mark.asyncio
async def test_process_due_paginates_beyond_batch_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """每页 50 条时按 keyset 游标翻页，跳过/失败行不会阻塞后续同租户申请。"""

    base = datetime(2026, 12, 20, 8, 30, tzinfo=UTC)
    first_page = [
        (UUID(int=index + 1), base + timedelta(seconds=index))
        for index in range(50)
    ]
    second_page = [(UUID(int=100), base + timedelta(seconds=100))]
    cursors: list[tuple[datetime, UUID] | None] = []

    async def fake_list(
        tenant_id: UUID, *, after: tuple[datetime, UUID] | None = None
    ) -> list[tuple[UUID, datetime]]:
        assert tenant_id == TENANT_ID
        cursors.append(after)
        return first_page if after is None else second_page

    async def fake_process(**_: object) -> str:
        return "processed"

    monkeypatch.setattr(expiry_module, "_list_due_request_ids", fake_list)
    monkeypatch.setattr(expiry_module, "_process_expired_request", fake_process)

    class _NeverStore:
        async def put(self, key: str, data: bytes, content_type: str) -> None:
            raise AssertionError("不应访问对象存储")

        async def get(self, key: str) -> bytes:
            raise AssertionError("不应访问对象存储")

        async def copy(self, source_key: str, dest_key: str) -> None:
            raise AssertionError("不应访问对象存储")

        async def delete(self, key: str) -> None:
            raise AssertionError("不应访问对象存储")

    result = await process_due_account_terminations(
        store=_NeverStore(), tenant_ids=[TENANT_ID]
    )
    assert result == {
        "tenants": 1,
        "candidates": 51,
        "processed": 51,
        "skipped": 0,
        "failed": 0,
    }
    assert cursors[0] is None
    assert cursors[1] == (first_page[-1][1], first_page[-1][0])