"""ConfigAwareChatOrchestrator 兜底语义单元测试：数据库不可读时 fail-closed。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr

from app.config import Settings
from app.config_center.runtime import ModelConfigMeta, meta_fingerprint
from app.harness import config_aware
from app.harness.config_aware import ConfigAwareChatOrchestrator
from app.harness.contracts import AgentEvent, AgentEventType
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


def _active_metas(version: int = 1) -> dict[str, ModelConfigMeta]:
    return {
        "llm": ModelConfigMeta(
            model_type="llm",
            status="active",
            config_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
            version=version,
            provider="openai_compat",
            base_url="https://db-llm.test/v1",
            model_name="db-model",
            api_key_mask="****1234",
        )
    }


class _FakePort:
    def __init__(self) -> None:
        self.closed = False
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1
        self.closed = True


class _FakeLoop:
    def __init__(self, gate: asyncio.Event | None = None) -> None:
        self.gate = gate
        self.calls: list[dict[str, Any]] = []

    async def run(self, **kwargs: Any) -> AsyncIterator[AgentEvent]:
        self.calls.append(kwargs)
        if self.gate is None:
            yield AgentEvent(type=AgentEventType.DELTA, payload={"event": "done"})
            return
        yield AgentEvent(type=AgentEventType.DELTA, payload={"event": "first"})
        await self.gate.wait()
        yield AgentEvent(type=AgentEventType.DELTA, payload={"event": "second"})


@pytest.mark.asyncio
async def test_eviction_defers_close_until_inflight_turn_ends_and_forwards_persist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = asyncio.Event()
    ports: list[_FakePort] = []
    loops: list[_FakeLoop] = []

    def fake_build_port(_effective: Settings) -> _FakePort:
        port = _FakePort()
        ports.append(port)
        return port

    def fake_build_loop(
        _effective: Settings, *, trace_sink: Any, llm_port: _FakePort
    ) -> _FakeLoop:
        loop = _FakeLoop(gate=gate if len(loops) == 0 else None)
        loops.append(loop)
        return loop

    monkeypatch.setattr(config_aware, "build_llm_port", fake_build_port)
    monkeypatch.setattr(config_aware, "build_chat_loop", fake_build_loop)

    settings = Settings(_env_file=None)
    orchestrator = ConfigAwareChatOrchestrator(
        base_settings=settings,
        trace_sink=InMemoryTraceSink(),
        base_llm_port=None,
        max_entries=1,
    )
    metas = _active_metas()
    fingerprint = meta_fingerprint(metas)

    async def fake_resolve_entry(
        *, tenant_id: UUID
    ) -> tuple[str, str, Settings, dict[str, ModelConfigMeta]]:
        return str(tenant_id), fingerprint, settings, metas

    monkeypatch.setattr(orchestrator, "_resolve_entry", fake_resolve_entry)

    tenant_a, tenant_b = uuid4(), uuid4()
    run_a = orchestrator.run(
        tenant_id=tenant_a,
        user_id=uuid4(),
        turn_id=uuid4(),
        message="hi a",
        permissions=frozenset(),
        persist=False,
    )
    first = await anext(run_a)
    assert first.payload["event"] == "first"
    assert loops[0].calls[0]["persist"] is False
    assert ports[0].closed is False

    # 容量为 1：B 进入时 A 仍在流式输出，不能关闭 A 的端口
    async for _ in orchestrator.run(
        tenant_id=tenant_b,
        user_id=uuid4(),
        turn_id=uuid4(),
        message="hi b",
        permissions=frozenset(),
        persist=True,
    ):
        pass
    assert loops[1].calls[0]["persist"] is True
    assert ports[0].closed is False
    assert ports[1].closed is False
    assert (str(tenant_a), fingerprint) in orchestrator._entries
    assert (str(tenant_b), fingerprint) in orchestrator._entries

    gate.set()
    assert [event.payload["event"] async for event in run_a] == ["second"]
    assert ports[0].closed is True
    assert (str(tenant_a), fingerprint) not in orchestrator._entries
    assert (str(tenant_b), fingerprint) in orchestrator._entries
    assert ports[1].closed is False

    await orchestrator.aclose()
    assert ports[1].closed is True


@pytest.mark.asyncio
async def test_new_fingerprint_retires_old_idle_entry_and_waits_for_inflight_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = asyncio.Event()
    ports: list[_FakePort] = []
    loops: list[_FakeLoop] = []

    def fake_build_port(_effective: Settings) -> _FakePort:
        port = _FakePort()
        ports.append(port)
        return port

    def fake_build_loop(
        _effective: Settings, *, trace_sink: Any, llm_port: _FakePort
    ) -> _FakeLoop:
        loop = _FakeLoop(gate=gate if len(loops) == 0 else None)
        loops.append(loop)
        return loop

    monkeypatch.setattr(config_aware, "build_llm_port", fake_build_port)
    monkeypatch.setattr(config_aware, "build_chat_loop", fake_build_loop)

    settings = Settings(_env_file=None)
    orchestrator = ConfigAwareChatOrchestrator(
        base_settings=settings,
        trace_sink=InMemoryTraceSink(),
        base_llm_port=None,
    )
    tenant_id = uuid4()
    current: dict[str, Any] = {"meta": _active_metas(1)}

    async def fake_resolve_entry(
        *, tenant_id: UUID
    ) -> tuple[str, str, Settings, dict[str, ModelConfigMeta]]:
        config = current["meta"]
        return str(tenant_id), meta_fingerprint(config), settings, config

    monkeypatch.setattr(orchestrator, "_resolve_entry", fake_resolve_entry)

    run_old = orchestrator.run(
        tenant_id=tenant_id,
        user_id=uuid4(),
        turn_id=uuid4(),
        message="old",
        permissions=frozenset(),
    )
    first = await anext(run_old)
    assert first.payload["event"] == "first"
    old_key = (str(tenant_id), meta_fingerprint(current["meta"]))

    # 配置切到新版本：旧条目正在流式中，先标记 retired 并移出缓存，不立即关端口
    current["meta"] = _active_metas(2)
    new_key = (str(tenant_id), meta_fingerprint(current["meta"]))
    async for _ in orchestrator.run(
        tenant_id=tenant_id,
        user_id=uuid4(),
        turn_id=uuid4(),
        message="new",
        permissions=frozenset(),
    ):
        pass
    assert old_key not in orchestrator._entries
    assert new_key in orchestrator._entries
    assert ports[0].closed is False
    assert ports[1].closed is False

    gate.set()
    assert [event.payload["event"] async for event in run_old] == ["second"]
    assert ports[0].closed is True
    assert ports[1].closed is False

    # 空闲旧指纹在下次配置切换时立即回收（不用等容量淘汰）
    current["meta"] = _active_metas(3)
    third_key = (str(tenant_id), meta_fingerprint(current["meta"]))
    async for _ in orchestrator.run(
        tenant_id=tenant_id,
        user_id=uuid4(),
        turn_id=uuid4(),
        message="newer",
        permissions=frozenset(),
    ):
        pass
    assert new_key not in orchestrator._entries
    assert third_key in orchestrator._entries
    assert ports[1].closed is True
    assert ports[2].closed is False

    await orchestrator.aclose()
    assert ports[2].closed is True