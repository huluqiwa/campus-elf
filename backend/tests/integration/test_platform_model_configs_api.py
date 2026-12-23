"""M6-SAAS-01A 集成/业务测试：平台模型配置 API、RLS、运行时解析与密钥生命周期。"""

from __future__ import annotations

import base64
import logging
import os
from collections.abc import AsyncIterator, Iterator
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth import revocation
from app.config import get_settings
from app.config_center.runtime import resolve_effective_settings_for_tenant
from app.db.session import dispose_engine
from app.harness.config_aware import ConfigAwareChatOrchestrator
from app.harness.llm import OpenAICompatLlm
from app.harness.trace import InMemoryTraceSink
from app.main import create_app
from tests.support.auth import login_platform, seed_platform_user
from tests.support.db import (
    clean_test_data,
    database_url,
    make_session_factory,
    make_test_engine,
    prepare_platform_context,
    prepare_tenant_context,
    upgrade_test_database,
)
from tests.support.dsn import assert_test_database_dsn

pytestmark = [pytest.mark.integration, pytest.mark.business]

VIEWER = "m6-saas01-viewer"
EDITOR = "m6-saas01-editor"
NO_PERMISSION = "m6-saas01-none"

CONFIG_VIEW = "platform.config.view"
CONFIG_EDIT = "platform.config.edit"

KEK_B64 = base64.b64encode(bytes(range(32))).decode()
API_KEY_V1 = "FAKE_LLM_KEY_V1_1234"
API_KEY_V2 = "FAKE_LLM_KEY_V2_9876"
API_KEY_V3 = "FAKE_LLM_KEY_V3_5555"


@pytest.fixture(scope="module")
def migrated_database() -> Iterator[None]:
    admin_url = os.environ.get("TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("TEST_DATABASE_URL 未设置；先启动测试栈并导出 TEST_*")
    assert_test_database_dsn(admin_url)
    upgrade_test_database()
    yield


@pytest.fixture
async def env(migrated_database: None, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    admin_engine = make_test_engine("admin")
    try:
        await clean_test_data(admin_engine)
        await seed_platform_user(admin_engine, account=VIEWER, permissions=(CONFIG_VIEW,))
        await seed_platform_user(
            admin_engine, account=EDITOR, permissions=(CONFIG_VIEW, CONFIG_EDIT)
        )
        await seed_platform_user(admin_engine, account=NO_PERMISSION, permissions=())
    finally:
        await admin_engine.dispose()

    monkeypatch.setenv("DATABASE_URL", database_url("tenant"))
    monkeypatch.setenv("PLATFORM_DATABASE_URL", database_url("platform"))
    monkeypatch.setenv("REDIS_URL", os.environ["TEST_REDIS_URL"])
    monkeypatch.setenv("ENCRYPTION_KEK", KEK_B64)
    monkeypatch.setenv("LLM_API_KEY", "env-llm-key-0000")
    monkeypatch.setenv("LLM_BASE_URL", "https://env-llm.test/v1")
    monkeypatch.setenv("LLM_MODEL", "env-llm-model")
    monkeypatch.setenv("TEI_EMBED_URL", "http://env-embed.test")
    monkeypatch.setenv("TEI_RERANK_URL", "http://env-rerank.test")
    get_settings.cache_clear()
    await revocation.reset_client()

    yield

    await revocation.reset_client()
    await dispose_engine()
    get_settings.cache_clear()


@pytest.fixture
async def client(env: None) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


async def _rows(sql: str, **params: object) -> list[tuple[object, ...]]:
    engine = make_test_engine("admin")
    try:
        factory = make_session_factory(engine)
        async with factory() as session:
            return [tuple(row) for row in (await session.execute(text(sql), params)).all()]
    finally:
        await engine.dispose()


async def _scalar(sql: str, **params: object) -> object:
    rows = await _rows(sql, **params)
    return rows[0][0] if rows else None


async def _execute(sql: str, **params: object) -> None:
    engine = make_test_engine("admin")
    try:
        factory = make_session_factory(engine)
        async with factory() as session, session.begin():
            await session.execute(text(sql), params)
    finally:
        await engine.dispose()


async def _platform_user_id(account: str) -> UUID:
    value = await _scalar(
        "select id from platform_users where account = :account", account=account
    )
    assert isinstance(value, UUID)
    return value


async def _seed_tenant(school_code: str) -> UUID:
    engine = make_test_engine("admin")
    try:
        factory = make_session_factory(engine)
        async with factory() as session, session.begin():
            tenant_id = await session.scalar(
                text(
                    "insert into tenants (school_code, name, status, activated_at) "
                    "values (:code, :name, 'active', now()) returning id"
                ),
                {"code": school_code, "name": f"测试校-{school_code}"},
            )
            assert tenant_id is not None
            return UUID(str(tenant_id))
    finally:
        await engine.dispose()


async def _insert_model_config(
    *,
    scope: str,
    tenant_id: UUID | None,
    model_type: str,
    provider: str,
    base_url: str,
    model_name: str,
    api_key_enc: str | None,
    api_key_mask: str | None,
    created_by: UUID,
    version: int = 1,
    status: str = "active",
    reason: str = "seed",
) -> UUID:
    engine = make_test_engine("admin")
    try:
        factory = make_session_factory(engine)
        async with factory() as session, session.begin():
            row_id = await session.scalar(
                text(
                    "insert into model_configs "
                    "(id, scope, tenant_id, model_type, provider, base_url, model_name, "
                    " api_key_enc, api_key_mask, version, status, created_by, reason) "
                    "values (gen_random_uuid(), :scope, :tenant_id, :model_type, :provider, "
                    " :base_url, :model_name, :api_key_enc, :api_key_mask, :version, "
                    " :status, :created_by, :reason) returning id"
                ),
                {
                    "scope": scope,
                    "tenant_id": tenant_id,
                    "model_type": model_type,
                    "provider": provider,
                    "base_url": base_url,
                    "model_name": model_name,
                    "api_key_enc": api_key_enc,
                    "api_key_mask": api_key_mask,
                    "version": version,
                    "status": status,
                    "created_by": created_by,
                    "reason": reason,
                },
            )
            assert row_id is not None
            return UUID(str(row_id))
    finally:
        await engine.dispose()


def _put_payload(
    *,
    base_url: str = "https://api.deepseek.test/v1",
    model_name: str = "deepseek-chat",
    api_key: str | None = API_KEY_V1,
    reason: str = "首次配置",
    expected_version: int = 0,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "provider": "openai_compat",
        "base_url": base_url,
        "model_name": model_name,
        "reason": reason,
        "expected_version": expected_version,
    }
    if api_key is not None:
        payload["api_key"] = api_key
    return payload


@pytest.mark.asyncio
async def test_list_requires_view_permission_and_reports_unconfigured(
    client: AsyncClient,
) -> None:
    viewer = await login_platform(client, VIEWER)
    forbidden = await login_platform(client, NO_PERMISSION)

    no_perm = await client.get("/api/v1/platform/model-configs", headers=forbidden)
    assert no_perm.status_code == 403, no_perm.text

    response = await client.get("/api/v1/platform/model-configs", headers=viewer)
    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["model_type"] for item in body] == ["llm", "embedding", "rerank"]
    assert all(item["status"] == "unconfigured" and item["version"] == 0 for item in body)
    assert all(item["has_api_key"] is False and item["api_key_masked"] is None for item in body)

    filtered = await client.get("/api/v1/platform/model-configs?model_type=llm", headers=viewer)
    assert filtered.status_code == 200, filtered.text
    assert [item["model_type"] for item in filtered.json()] == ["llm"]

    reserved = await client.get("/api/v1/platform/model-configs?model_type=vlm", headers=viewer)
    assert reserved.status_code == 422, reserved.text
    unknown = await client.get("/api/v1/platform/model-configs?model_type=tts", headers=viewer)
    assert unknown.status_code == 404, unknown.text


@pytest.mark.asyncio
async def test_write_requires_edit_permission_and_reason_and_api_key(
    client: AsyncClient,
) -> None:
    viewer = await login_platform(client, VIEWER)
    editor = await login_platform(client, EDITOR)

    denied = await client.put(
        "/api/v1/platform/model-configs/llm", json=_put_payload(), headers=viewer
    )
    assert denied.status_code == 403, denied.text
    assert await _scalar("select count(*) from model_configs") == 0

    missing_key = await client.put(
        "/api/v1/platform/model-configs/llm",
        json=_put_payload(api_key=None),
        headers=editor,
    )
    assert missing_key.status_code == 422, missing_key.text

    blank_reason = await client.put(
        "/api/v1/platform/model-configs/llm",
        json=_put_payload(reason="   "),
        headers=editor,
    )
    assert blank_reason.status_code == 422, blank_reason.text

    bad_provider = await client.put(
        "/api/v1/platform/model-configs/llm",
        json={**_put_payload(), "provider": "tei"},
        headers=editor,
    )
    assert bad_provider.status_code == 422, bad_provider.text

    vlm = await client.put(
        "/api/v1/platform/model-configs/vlm",
        json={**_put_payload(), "provider": "openai_compat"},
        headers=editor,
    )
    assert vlm.status_code == 422, vlm.text
    unknown = await client.put(
        "/api/v1/platform/model-configs/tts",
        json={**_put_payload(), "provider": "openai_compat"},
        headers=editor,
    )
    assert unknown.status_code == 404, unknown.text

    assert await _scalar("select count(*) from model_configs") == 0
    denied_audits = await _scalar(
        "select count(*) from audit_logs where action = 'auth.permission.denied'"
    )
    assert int(str(denied_audits)) >= 1


@pytest.mark.asyncio
async def test_full_lifecycle_masks_secrets_persists_ciphertext_and_audits(
    client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    editor = await login_platform(client, EDITOR)
    editor_id = await _platform_user_id(EDITOR)

    created = await client.put(
        "/api/v1/platform/model-configs/llm", json=_put_payload(), headers=editor
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["model_type"] == "llm"
    assert body["provider"] == "openai_compat"
    assert body["version"] == 1
    assert body["status"] == "active"
    assert body["has_api_key"] is True
    assert body["api_key_masked"] == "****1234"
    assert "api_key_enc" not in body and "api_key" not in body
    serialized = created.text
    assert API_KEY_V1 not in serialized

    stored = await _rows(
        "select api_key_enc, api_key_mask, status, version from model_configs "
        "where scope = 'global' and model_type = 'llm'"
    )
    assert len(stored) == 1
    enc1, mask1, status1, version1 = stored[0]
    assert isinstance(enc1, str) and enc1.startswith("env1.")
    assert API_KEY_V1 not in enc1 and mask1 == "****1234"
    assert status1 == "active" and version1 == 1

    fetched = await client.get("/api/v1/platform/model-configs", headers=editor)
    assert fetched.status_code == 200
    assert API_KEY_V1 not in fetched.text and "env1." not in fetched.text

    audit_rows = await _rows(
        "select action, resource_id, actor_id, metadata_json from audit_logs "
        "where resource_type = 'model_config' order by sequence desc limit 1"
    )
    assert len(audit_rows) == 1
    action, resource_id, actor_id, metadata = audit_rows[0]
    assert action == "platform.model_config.updated"
    assert str(resource_id) == "global:global:llm"
    assert actor_id == editor_id
    assert isinstance(metadata, dict)
    assert metadata["version"] == 1 and metadata["previous_version"] == 0
    assert metadata["api_key_masked"] == "****1234"
    metadata_text = str(metadata)
    assert API_KEY_V1 not in metadata_text and "env1." not in metadata_text

    # 修改非密钥字段：不能夹带 api_key；省略 api_key 沿用密文
    rejected_update = await client.put(
        "/api/v1/platform/model-configs/llm",
        json=_put_payload(api_key="FAKE_LLM_KEY_NEW_0000", expected_version=1),
        headers=editor,
    )
    assert rejected_update.status_code == 422, rejected_update.text

    updated = await client.put(
        "/api/v1/platform/model-configs/llm",
        json=_put_payload(
            base_url="https://api2.deepseek.test/v1",
            model_name="deepseek-chat-v2",
            api_key=None,
            reason="切换服务地址",
            expected_version=1,
        ),
        headers=editor,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["version"] == 2
    assert updated.json()["api_key_masked"] == "****1234"
    statuses = await _rows(
        "select version, status from model_configs where model_type = 'llm' order by version"
    )
    assert statuses == [(1, "superseded"), (2, "active")]

    # 乐观锁冲突：旧 expected_version 不得覆盖且不新增审计
    audit_before_conflict = await _scalar(
        "select count(*) from audit_logs where resource_type = 'model_config'"
    )
    conflict = await client.post(
        "/api/v1/platform/model-configs/llm/rotate",
        json={"api_key": API_KEY_V2, "reason": "并发修改", "expected_version": 1},
        headers=editor,
    )
    assert conflict.status_code == 409, conflict.text
    conflict_body = conflict.json()["detail"]
    assert conflict_body["code"] == "CONFIG_VERSION_CONFLICT"
    assert conflict_body["current"]["version"] == 2
    assert conflict_body["current"]["api_key_masked"] == "****1234"
    assert API_KEY_V1 not in conflict.text and API_KEY_V2 not in conflict.text
    assert (
        await _scalar("select count(*) from audit_logs where resource_type = 'model_config'")
        == audit_before_conflict
    )

    rotated = await client.post(
        "/api/v1/platform/model-configs/llm/rotate",
        json={"api_key": API_KEY_V2, "reason": "定期轮换", "expected_version": 2},
        headers=editor,
    )
    assert rotated.status_code == 200, rotated.text
    assert rotated.json()["version"] == 3
    assert rotated.json()["api_key_masked"] == "****9876"

    revoked = await client.post(
        "/api/v1/platform/model-configs/llm/revoke",
        json={"reason": "疑似泄露", "expected_version": 3},
        headers=editor,
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["status"] == "revoked"
    assert revoked.json()["version"] == 3

    cannot_rotate_revoked = await client.post(
        "/api/v1/platform/model-configs/llm/rotate",
        json={"api_key": API_KEY_V3, "reason": "撤销后重试", "expected_version": 3},
        headers=editor,
    )
    assert cannot_rotate_revoked.status_code == 409, cannot_rotate_revoked.text

    cannot_rollback_revoked = await client.post(
        "/api/v1/platform/model-configs/llm/rollback",
        json={"target_version": 3, "reason": "撤销后重试", "expected_version": 3},
        headers=editor,
    )
    assert cannot_rollback_revoked.status_code == 409, cannot_rollback_revoked.text

    rolled = await client.post(
        "/api/v1/platform/model-configs/llm/rollback",
        json={"target_version": 1, "reason": "回滚到初始版本", "expected_version": 3},
        headers=editor,
    )
    assert rolled.status_code == 200, rolled.text
    assert rolled.json()["version"] == 4
    assert rolled.json()["status"] == "active"
    assert rolled.json()["api_key_masked"] == "****1234"

    rows = await _rows(
        "select version, status, api_key_enc, api_key_mask from model_configs "
        "where model_type = 'llm' order by version"
    )
    assert [(str(row[0]), str(row[1])) for row in rows] == [
        ("1", "superseded"),
        ("2", "superseded"),
        ("3", "revoked"),
        ("4", "active"),
    ]
    assert rows[3][2] == rows[0][2]  # 回滚复用 v1 密文，不重新生成
    assert all(API_KEY_V1 not in str(row[2]) and API_KEY_V2 not in str(row[2]) for row in rows)

    actions = await _rows(
        "select action from audit_logs where resource_type = 'model_config' order by sequence"
    )
    assert [row[0] for row in actions] == [
        "platform.model_config.updated",
        "platform.model_config.updated",
        "platform.model_config.rotated",
        "platform.model_config.revoked",
        "platform.model_config.rolled_back",
    ]
    # 日志不得包含任何明文密钥或信封密文（含 409 冲突与校验失败路径）
    for secret in (API_KEY_V1, API_KEY_V2, API_KEY_V3, "FAKE_LLM_KEY_NEW_0000", "env1."):
        assert secret not in caplog.text


@pytest.mark.asyncio
async def test_runtime_resolution_follows_db_rotate_revoke_rollback_and_corruption(
    client: AsyncClient, env: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    tenant_id = await _seed_tenant("SAAS01RUNTIME")
    editor = await login_platform(client, EDITOR)
    base_settings = get_settings()
    assert base_settings.llm_api_key is not None
    assert base_settings.llm_api_key.get_secret_value() == "env-llm-key-0000"

    # 无 DB 记录：完全沿用 .env
    effective = await resolve_effective_settings_for_tenant(tenant_id, settings=base_settings)
    assert effective.llm_api_key is not None
    assert effective.llm_api_key.get_secret_value() == "env-llm-key-0000"
    assert effective.llm_model == "env-llm-model"
    assert effective.tei_embed_url == "http://env-embed.test"
    assert effective.tei_rerank_url == "http://env-rerank.test"

    created = await client.put(
        "/api/v1/platform/model-configs/llm", json=_put_payload(), headers=editor
    )
    assert created.status_code == 200, created.text

    effective = await resolve_effective_settings_for_tenant(tenant_id, settings=base_settings)
    assert effective.llm_api_key is not None
    assert effective.llm_api_key.get_secret_value() == API_KEY_V1
    assert effective.llm_base_url == "https://api.deepseek.test/v1"
    assert effective.llm_model == "deepseek-chat"
    assert effective.tei_embed_url == "http://env-embed.test"

    rotated = await client.post(
        "/api/v1/platform/model-configs/llm/rotate",
        json={"api_key": API_KEY_V2, "reason": "轮换", "expected_version": 1},
        headers=editor,
    )
    assert rotated.status_code == 200, rotated.text
    effective = await resolve_effective_settings_for_tenant(tenant_id, settings=base_settings)
    assert effective.llm_api_key is not None
    assert effective.llm_api_key.get_secret_value() == API_KEY_V2

    revoked = await client.post(
        "/api/v1/platform/model-configs/llm/revoke",
        json={"reason": "撤销", "expected_version": 2},
        headers=editor,
    )
    assert revoked.status_code == 200, revoked.text
    effective = await resolve_effective_settings_for_tenant(tenant_id, settings=base_settings)
    assert effective.llm_api_key is None
    assert effective.llm_base_url is None
    assert effective.llm_model is None
    # 其他模型类型不受影响，撤销也不回落 .env
    assert effective.tei_embed_url == "http://env-embed.test"

    rolled = await client.post(
        "/api/v1/platform/model-configs/llm/rollback",
        json={"target_version": 1, "reason": "回滚", "expected_version": 2},
        headers=editor,
    )
    assert rolled.status_code == 200, rolled.text
    effective = await resolve_effective_settings_for_tenant(tenant_id, settings=base_settings)
    assert effective.llm_api_key is not None
    assert effective.llm_api_key.get_secret_value() == API_KEY_V1

    # 密文损坏：fail-closed 清空该模型，不回落 .env 的旧 key
    await _execute(
        "update model_configs set api_key_enc = :bad "
        "where scope = 'global' and model_type = 'llm' and status = 'active'",
        bad="env1." + "x" * 30,
    )
    effective = await resolve_effective_settings_for_tenant(tenant_id, settings=base_settings)
    assert effective.llm_api_key is None
    assert effective.llm_base_url is None
    assert effective.llm_model is None
    # 解密失败告警不得泄露明文密钥、密文或损坏密文内容
    for secret in (API_KEY_V1, API_KEY_V2, "env1.", "x" * 30):
        assert secret not in caplog.text


@pytest.mark.asyncio
async def test_runtime_resolution_embedding_without_key_and_db_overrides_env(
    client: AsyncClient, env: None
) -> None:
    tenant_id = await _seed_tenant("SAAS01EMBED")
    editor = await login_platform(client, EDITOR)
    response = await client.put(
        "/api/v1/platform/model-configs/embedding",
        json={
            "provider": "tei",
            "base_url": "http://db-embed.test/",
            "model_name": "bge-m3",
            "reason": "切换嵌入服务",
            "expected_version": 0,
        },
        headers=editor,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["has_api_key"] is False
    assert body["api_key_masked"] is None
    assert body["base_url"] == "http://db-embed.test"

    effective = await resolve_effective_settings_for_tenant(
        tenant_id, settings=get_settings()
    )
    assert effective.tei_embed_url == "http://db-embed.test"
    assert effective.tei_embed_api_key is None
    assert effective.tei_rerank_url == "http://env-rerank.test"


@pytest.mark.asyncio
async def test_config_aware_orchestrator_caches_by_fingerprint_and_rotates(
    client: AsyncClient, env: None
) -> None:
    tenant_id = await _seed_tenant("SAAS01CACHE")
    editor = await login_platform(client, EDITOR)
    base_port = object()
    orchestrator = ConfigAwareChatOrchestrator(
        base_settings=get_settings(),
        trace_sink=InMemoryTraceSink(),
        base_llm_port=base_port,  # type: ignore[arg-type]
        max_entries=2,
    )

    tenant_key, fingerprint, effective, metas, _seq = await orchestrator._resolve_entry(
        tenant_id=tenant_id
    )
    fallback_entry = await orchestrator._get_entry(
        tenant_key=tenant_key, fingerprint=fingerprint, effective=effective, metas=metas
    )
    assert fallback_entry.llm_port is base_port
    assert fallback_entry.owns_llm_port is False

    created = await client.put(
        "/api/v1/platform/model-configs/llm", json=_put_payload(), headers=editor
    )
    assert created.status_code == 200, created.text
    tenant_key, fp1, effective1, metas1, _ = await orchestrator._resolve_entry(tenant_id=tenant_id)
    entry_v1 = await orchestrator._get_entry(
        tenant_key=tenant_key, fingerprint=fp1, effective=effective1, metas=metas1
    )
    assert entry_v1.owns_llm_port is True
    assert isinstance(entry_v1.llm_port, OpenAICompatLlm)
    assert entry_v1.llm_port._api_key.get_secret_value() == API_KEY_V1

    # 同一指纹命中缓存，端口对象复用（熔断器状态保持）
    tenant_key_again, fp1_again, _, _, _ = await orchestrator._resolve_entry(
        tenant_id=tenant_id
    )
    assert (tenant_key_again, fp1_again) == (tenant_key, fp1)
    cached = await orchestrator._get_entry(
        tenant_key=tenant_key, fingerprint=fp1, effective=effective1, metas=metas1
    )
    assert cached is entry_v1

    rotated = await client.post(
        "/api/v1/platform/model-configs/llm/rotate",
        json={"api_key": API_KEY_V2, "reason": "轮换缓存", "expected_version": 1},
        headers=editor,
    )
    assert rotated.status_code == 200, rotated.text
    tenant_key, fp2, effective2, metas2, _ = await orchestrator._resolve_entry(tenant_id=tenant_id)
    assert fp2 != fp1
    entry_v2 = await orchestrator._get_entry(
        tenant_key=tenant_key, fingerprint=fp2, effective=effective2, metas=metas2
    )
    assert entry_v2 is not entry_v1
    assert isinstance(entry_v2.llm_port, OpenAICompatLlm)
    assert entry_v2.llm_port._api_key.get_secret_value() == API_KEY_V2

    revoked = await client.post(
        "/api/v1/platform/model-configs/llm/revoke",
        json={"reason": "撤销缓存", "expected_version": 2},
        headers=editor,
    )
    assert revoked.status_code == 200, revoked.text
    tenant_key, fp3, effective3, metas3, _ = await orchestrator._resolve_entry(tenant_id=tenant_id)
    entry_revoked = await orchestrator._get_entry(
        tenant_key=tenant_key, fingerprint=fp3, effective=effective3, metas=metas3
    )
    assert entry_revoked.llm_port is None
    assert entry_revoked.owns_llm_port is False

    # max_entries=2：写入第 3 个条目会淘汰并关闭最早的 v1 端口
    assert entry_v1.owns_llm_port is True
    assert isinstance(entry_v1.llm_port, OpenAICompatLlm)
    assert entry_v1.llm_port._client.is_closed()
    await orchestrator.aclose()
    assert orchestrator._entries == {}


@pytest.mark.asyncio
async def test_model_configs_rls_tenant_isolation_and_write_denial(env: None) -> None:
    tenant_a = await _seed_tenant("SAAS01RLSA")
    tenant_b = await _seed_tenant("SAAS01RLSB")
    editor_id = await _platform_user_id(EDITOR)
    dummy_enc = "env1." + "x" * 40
    await _insert_model_config(
        scope="global",
        tenant_id=None,
        model_type="llm",
        provider="openai_compat",
        base_url="https://global.test/v1",
        model_name="global-model",
        api_key_enc=dummy_enc,
        api_key_mask="****obal",
        created_by=editor_id,
    )
    await _insert_model_config(
        scope="tenant",
        tenant_id=tenant_a,
        model_type="llm",
        provider="openai_compat",
        base_url="https://a.test/v1",
        model_name="a-model",
        api_key_enc=dummy_enc,
        api_key_mask="****aaaa",
        created_by=editor_id,
    )
    await _insert_model_config(
        scope="tenant",
        tenant_id=tenant_b,
        model_type="llm",
        provider="openai_compat",
        base_url="https://b.test/v1",
        model_name="b-model",
        api_key_enc=dummy_enc,
        api_key_mask="****bbbb",
        created_by=editor_id,
    )

    tenant_engine: AsyncEngine = make_test_engine("tenant")
    try:
        factory = make_session_factory(tenant_engine)
        async with factory() as session, session.begin():
            await prepare_tenant_context(session, tenant_a)
            rows = (
                await session.execute(
                    text(
                        "select scope, tenant_id, base_url from model_configs order by scope, tenant_id"
                    )
                )
            ).all()
        assert [(row[0], row[1], row[2]) for row in rows] == [
            ("global", None, "https://global.test/v1"),
            ("tenant", tenant_a, "https://a.test/v1"),
        ]

        async with factory() as session, session.begin():
            await prepare_tenant_context(session, tenant_b)
            visible = (
                await session.execute(
                    text("select tenant_id from model_configs where scope = 'tenant'")
                )
            ).all()
        assert [row[0] for row in visible] == [tenant_b]

        with pytest.raises(DBAPIError):
            async with factory() as session, session.begin():
                await prepare_tenant_context(session, tenant_a)
                await session.execute(
                    text(
                        "insert into model_configs "
                        "(id, scope, tenant_id, model_type, provider, base_url, model_name, "
                        " version, status, created_by, reason) values "
                        "(gen_random_uuid(), 'tenant', :tid, 'embedding', 'tei', "
                        " 'http://x.test', 'bge-m3', 1, 'active', :by, '越权写')"
                    ),
                    {"tid": tenant_a, "by": editor_id},
                )

        with pytest.raises(DBAPIError):
            async with factory() as session, session.begin():
                await prepare_tenant_context(session, tenant_a)
                await session.execute(
                    text("update model_configs set model_name = 'hacked' where scope = 'global'")
                )
    finally:
        await tenant_engine.dispose()

    platform_engine: AsyncEngine = make_test_engine("platform")
    try:
        factory = make_session_factory(platform_engine)
        async with factory() as session, session.begin():
            without_context = await session.scalar(text("select count(*) from model_configs"))
        assert without_context == 0

        async with factory() as session, session.begin():
            await prepare_platform_context(session)
            with_context = await session.scalar(text("select count(*) from model_configs"))
            await session.execute(
                text(
                    "update model_configs set model_name = 'platform-updated' "
                    "where scope = 'global'"
                )
            )
        assert with_context == 3

        async with factory() as session, session.begin():
            await prepare_platform_context(session)
            updated = await session.scalar(
                text("select model_name from model_configs where scope = 'global'")
            )
            assert updated == "platform-updated"

        with pytest.raises(DBAPIError):
            async with factory() as session, session.begin():
                await session.execute(
                    text(
                        "insert into model_configs "
                        "(id, scope, tenant_id, model_type, provider, base_url, model_name, "
                        " version, status, created_by, reason) values "
                        "(gen_random_uuid(), 'global', null, 'embedding', 'tei', "
                        " 'http://noctx.test', 'bge-m3', 1, 'active', :by, '无上下文写入')"
                    ),
                    {"by": editor_id},
                )
    finally:
        await platform_engine.dispose()