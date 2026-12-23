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

    tenant_key, fingerprint, effective, metas, _seq = await orchestrator._resolve_entry(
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


class _GatedClosePort(_FakePort):
    def __init__(self, gate: asyncio.Event) -> None:
        super().__init__()
        self.gate = gate
        self.close_started = asyncio.Event()

    async def aclose(self) -> None:
        self.close_calls += 1
        self.close_started.set()
        await self.gate.wait()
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
    ) -> tuple[str, str, Settings, dict[str, ModelConfigMeta], int]:
        return str(tenant_id), fingerprint, settings, metas, 1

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

    seq = 0

    async def fake_resolve_entry(
        *, tenant_id: UUID
    ) -> tuple[str, str, Settings, dict[str, ModelConfigMeta], int]:
        nonlocal seq
        seq += 1
        config = current["meta"]
        return str(tenant_id), meta_fingerprint(config), settings, config, seq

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


async def _drain(iterator: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [event async for event in iterator]


@pytest.mark.asyncio
async def test_stale_fingerprint_cannot_retire_new_entry_while_old_port_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    close_gate = asyncio.Event()
    ports: list[_FakePort] = []
    loops: list[_FakeLoop] = []

    def fake_build_port(_effective: Settings) -> _FakePort:
        port: _FakePort = _GatedClosePort(close_gate) if not ports else _FakePort()
        ports.append(port)
        return port

    def fake_build_loop(
        _effective: Settings, *, trace_sink: Any, llm_port: _FakePort
    ) -> _FakeLoop:
        loop = _FakeLoop()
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
    metas1, metas2 = _active_metas(1), _active_metas(2)
    fp1, fp2 = meta_fingerprint(metas1), meta_fingerprint(metas2)
    tenant_key = str(uuid4())

    # 先让旧指纹 F1 成为空闲缓存条目（seq=1）
    await orchestrator._get_entry(
        tenant_key=tenant_key,
        fingerprint=fp1,
        effective=settings,
        metas=metas1,
        seq=1,
    )

    responses: asyncio.Queue[
        tuple[str, str, Settings, dict[str, ModelConfigMeta], int]
    ] = asyncio.Queue()

    async def fake_resolve_entry(
        *, tenant_id: UUID
    ) -> tuple[str, str, Settings, dict[str, ModelConfigMeta], int]:
        return await responses.get()

    monkeypatch.setattr(orchestrator, "_resolve_entry", fake_resolve_entry)

    # B 解析新指纹 F2（seq=3），发布条目后停在关闭旧 F1 端口的 await 中
    await responses.put((tenant_key, fp2, settings, metas2, 3))
    task_b = asyncio.create_task(
        _drain(
            orchestrator.run(
                tenant_id=UUID(tenant_key),
                user_id=uuid4(),
                turn_id=uuid4(),
                message="new config",
                permissions=frozenset(),
            )
        )
    )
    gated_port = ports[0]
    assert isinstance(gated_port, _GatedClosePort)
    await gated_port.close_started.wait()

    # A 持有轮换前解析出的旧指纹 F1（seq=2），在 B 关闭旧端口时进入：
    # 不能覆盖/退休 B 的 F2，也不能关闭 B 的端口，应改为复用 F2。
    await responses.put((tenant_key, fp1, settings, metas1, 2))
    events_a = await _drain(
        orchestrator.run(
            tenant_id=UUID(tenant_key),
            user_id=uuid4(),
            turn_id=uuid4(),
            message="stale config",
            permissions=frozenset(),
        )
    )
    assert [event.payload["event"] for event in events_a] == ["done"]

    new_key = (tenant_key, fp2)
    new_entry = orchestrator._entries[new_key]
    assert orchestrator._entries.keys() == {new_key}
    assert new_entry.closed is False
    assert new_entry.retired is False
    assert new_entry.in_use == 1  # B 仍持有认领
    assert ports[1].closed is False  # F2 端口未被关闭
    assert ports[2].closed is True  # A 临时构建的旧指纹端口已丢弃关闭
    assert ports[0].closed is False  # 旧 F1 仍停在关闭 await 中

    close_gate.set()
    events_b = await task_b
    assert [event.payload["event"] for event in events_b] == ["done"]
    assert ports[0].closed is True
    assert new_entry.closed is False
    assert new_entry.retired is False
    assert new_entry.in_use == 0
    assert orchestrator._entries[new_key] is new_entry

    await orchestrator.aclose()
    assert ports[1].closed is True


@pytest.mark.asyncio
async def test_resolve_cache_hit_keeps_db_effective_settings_after_entry_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_settings = Settings(
        _env_file=None,
        llm_api_key=SecretStr("env-llm-key"),
        llm_base_url="https://env-llm.test/v1",
        llm_model="env-model",
    )
    db_settings = Settings(
        _env_file=None,
        llm_api_key=SecretStr("db-llm-key"),
        llm_base_url="https://db-llm.test/v1",
        llm_model="db-model",
    )
    captured: list[Settings] = []
    ports: list[_FakePort] = []

    def fake_build_port(effective: Settings) -> _FakePort:
        captured.append(effective)
        port = _FakePort()
        ports.append(port)
        return port

    def fake_build_loop(
        _effective: Settings, *, trace_sink: Any, llm_port: _FakePort
    ) -> _FakeLoop:
        return _FakeLoop()

    monkeypatch.setattr(config_aware, "build_llm_port", fake_build_port)
    monkeypatch.setattr(config_aware, "build_chat_loop", fake_build_loop)

    orchestrator = ConfigAwareChatOrchestrator(
        base_settings=base_settings,
        trace_sink=InMemoryTraceSink(),
        base_llm_port=None,
    )
    metas = _active_metas()
    fingerprint = meta_fingerprint(metas)
    tenant_key = str(TENANT)
    await orchestrator._get_entry(
        tenant_key=tenant_key,
        fingerprint=fingerprint,
        effective=db_settings,
        metas=metas,
        seq=1,
    )

    @asynccontextmanager
    async def evicting_session(**_kwargs: Any) -> AsyncIterator[Any]:
        try:
            yield object()
        finally:
            # 模拟缓存命中返回后、db_session.__aexit__ 挂起期间条目被淘汰关闭
            evicted = orchestrator._entries.pop((tenant_key, fingerprint), None)
            if evicted is not None:
                await orchestrator._close_entry(evicted)

    async def fake_load_meta(_session: Any) -> dict[str, ModelConfigMeta]:
        return metas

    monkeypatch.setattr(config_aware, "db_session", evicting_session)
    monkeypatch.setattr(config_aware, "load_global_model_meta", fake_load_meta)
    monkeypatch.setattr(config_aware, "meta_fingerprint", lambda _m: fingerprint)

    (
        got_tenant,
        got_fp,
        got_effective,
        got_metas,
        got_seq,
    ) = await orchestrator._resolve_entry(tenant_id=TENANT)
    assert (got_tenant, got_fp) == (tenant_key, fingerprint)
    assert got_effective is db_settings
    assert got_metas is metas
    assert orchestrator._entries == {}

    captured.clear()
    rebuilt = await orchestrator._get_entry(
        tenant_key=got_tenant,
        fingerprint=got_fp,
        effective=got_effective,
        metas=got_metas,
        seq=got_seq,
        claim=True,
    )
    assert captured == [db_settings]
    assert rebuilt.effective is db_settings
    rebuilt.in_use -= 1
    await orchestrator.aclose()
    assert ports[0].closed is True
    assert ports[1].closed is True


@pytest.mark.asyncio
async def test_close_entry_can_retry_after_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = asyncio.Event()
    ports: list[_FakePort] = []

    def fake_build_port(_effective: Settings) -> _FakePort:
        port = _GatedClosePort(gate)
        ports.append(port)
        return port

    def fake_build_loop(
        _effective: Settings, *, trace_sink: Any, llm_port: _FakePort
    ) -> _FakeLoop:
        return _FakeLoop()

    monkeypatch.setattr(config_aware, "build_llm_port", fake_build_port)
    monkeypatch.setattr(config_aware, "build_chat_loop", fake_build_loop)

    settings = Settings(_env_file=None)
    orchestrator = ConfigAwareChatOrchestrator(
        base_settings=settings,
        trace_sink=InMemoryTraceSink(),
        base_llm_port=None,
    )
    metas = _active_metas()
    entry = await orchestrator._get_entry(
        tenant_key=str(TENANT),
        fingerprint=meta_fingerprint(metas),
        effective=settings,
        metas=metas,
        seq=1,
    )
    gated_port = ports[0]
    assert isinstance(gated_port, _GatedClosePort)

    closing = asyncio.create_task(orchestrator._close_entry(entry))
    await gated_port.close_started.wait()
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert gated_port.closed is False
    assert entry.closed is False
    assert gated_port.close_calls == 1

    gate.set()
    await orchestrator._close_entry(entry)
    assert gated_port.closed is True
    assert entry.closed is True
    assert gated_port.close_calls == 2
    await orchestrator.aclose()


@pytest.mark.asyncio
async def test_eviction_skips_inflight_oldest_and_evicts_idle_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ports: list[_FakePort] = []

    def fake_build_port(_effective: Settings) -> _FakePort:
        port = _FakePort()
        ports.append(port)
        return port

    def fake_build_loop(
        _effective: Settings, *, trace_sink: Any, llm_port: _FakePort
    ) -> _FakeLoop:
        return _FakeLoop()

    monkeypatch.setattr(config_aware, "build_llm_port", fake_build_port)
    monkeypatch.setattr(config_aware, "build_chat_loop", fake_build_loop)

    settings = Settings(_env_file=None)
    orchestrator = ConfigAwareChatOrchestrator(
        base_settings=settings,
        trace_sink=InMemoryTraceSink(),
        base_llm_port=None,
        max_entries=2,
    )
    metas = _active_metas()
    fingerprint = meta_fingerprint(metas)
    tenant_a, tenant_b, tenant_c = str(uuid4()), str(uuid4()), str(uuid4())

    entry_a = await orchestrator._get_entry(
        tenant_key=tenant_a,
        fingerprint=fingerprint,
        effective=settings,
        metas=metas,
        seq=1,
        claim=True,
    )
    entry_b = await orchestrator._get_entry(
        tenant_key=tenant_b,
        fingerprint=fingerprint,
        effective=settings,
        metas=metas,
        seq=2,
    )
    entry_c = await orchestrator._get_entry(
        tenant_key=tenant_c,
        fingerprint=fingerprint,
        effective=settings,
        metas=metas,
        seq=3,
        claim=True,
    )
    assert orchestrator._entries.keys() == {
        (tenant_a, fingerprint),
        (tenant_c, fingerprint),
    }
    assert ports[1].closed is True  # 队首 A 在用，跳过并淘汰空闲的 B
    assert ports[0].closed is False
    assert ports[2].closed is False
    assert entry_b.retired is True

    entry_a.in_use -= 1
    entry_c.in_use -= 1
    await orchestrator.aclose()
    assert ports[0].closed is True
    assert ports[2].closed is True