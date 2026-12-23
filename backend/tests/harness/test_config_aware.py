"""ConfigAwareChatOrchestrator 兜底语义单元测试：数据库不可读时 fail-closed。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import pytest
from pydantic import SecretStr

from app.config import Settings
from app.harness import config_aware
from app.harness.config_aware import ConfigAwareChatOrchestrator
from app.harness.trace import InMemoryTraceSink
from tests.support.llm import FakeLlm

TENANT = UUID("11111111-1111-1111-1111-111111111111")


@asynccontextmanager
async def _broken_session(**_kwargs: Any) -> AsyncIterator[Any]:
    raise RuntimeError("database down")
    yield None  # pragma: no cover


@pytest.mark.asyncio
async def test_db_failure_disables_all_models_instead_of_falling_back_to_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DB 读失败不能回落 .env 的旧密钥（撤销后的模型必须仍 fail-closed）。"""

    monkeypatch.setattr(config_aware, "db_session", _broken_session)
    settings = Settings(
        _env_file=None,
        llm_api_key=SecretStr("env-llm-key"),
        llm_base_url="https://env-llm.test/v1",
        llm_model="env-model",
        tei_embed_url="http://env-embed.test",
        tei_rerank_url="http://env-rerank.test",
    )
    base_port = FakeLlm.answer("base")
    orchestrator = ConfigAwareChatOrchestrator(
        base_settings=settings,
        trace_sink=InMemoryTraceSink(),
        base_llm_port=base_port,
    )

    tenant_key, fingerprint, effective, metas = await orchestrator._resolve_entry(
        tenant_id=TENANT
    )

    assert tenant_key == str(TENANT)
    assert fingerprint == "config-unavailable"
    assert effective.llm_api_key is None
    assert effective.llm_base_url is None
    assert effective.llm_model is None
    assert effective.tei_embed_url == ""
    assert effective.tei_rerank_url == ""
    assert metas is not None
    assert {meta.status for meta in metas.values()} == {"revoked"}

    entry = await orchestrator._get_entry(
        tenant_key=tenant_key, fingerprint=fingerprint, effective=effective, metas=metas
    )
    assert entry.llm_port is None
    assert entry.owns_llm_port is False

    # 清理缓存不抛错
    await orchestrator.aclose()
    assert orchestrator._entries == {}