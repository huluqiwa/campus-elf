"""按配置指纹缓存对话编排器（M6-SAAS-01A 运行时生效）。

默认装配（未注入 `chat_loop` / `llm_port`）时使用：
- 每个回合开始用租户连接读取全局模型配置元数据（RLS 只允许全局 + 本校）；
- 指纹不变 → 复用缓存里的 `ChatOrchestrator`（熔断器状态保持）；
- 指纹变化/首次 → 重新解析生效配置并构建新编排器（旧条目淘汰时关闭其自有
  LLM 端口）；
- 数据库读取异常 → 记录安全告警并按 fail-closed 停用所有模型（绝不回落 `.env`，
  避免已撤销的配置在数据库故障时被环境变量里的旧密钥顶替）；
- 单个模型解密失败由解析层按该类型 fail-closed（不回落 `.env`）。
"""

import logging
from collections import OrderedDict
from collections.abc import AsyncIterator
from dataclasses import dataclass
from uuid import UUID

from app.config import Settings
from app.config_center.runtime import (
    ModelConfigMeta,
    disabled_model_metas,
    disabled_settings,
    load_global_model_meta,
    meta_fingerprint,
    resolve_settings_from_session,
)
from app.db.session import db_session
from app.harness.chat_assembly import build_chat_loop
from app.harness.contracts import AgentEvent
from app.harness.llm import LlmPort, build_llm_port
from app.harness.orchestrator import ChatOrchestrator
from app.harness.trace import TraceSink

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _CachedLoop:
    orchestrator: ChatOrchestrator
    llm_port: LlmPort | None
    owns_llm_port: bool
    in_use: int = 0
    retired: bool = False
    closed: bool = False


async def _close_port(port: LlmPort | None) -> None:
    if port is None:
        return
    aclose = getattr(port, "aclose", None)
    if aclose is None:
        return
    try:
        await aclose()
    except Exception as exc:  # 关闭失败只记类型，不影响主流程
        logger.warning("关闭缓存 LLM 端口失败：%s", type(exc).__name__)


class ConfigAwareChatOrchestrator:
    """按租户 + 模型配置指纹选择/构建对话编排器。"""

    def __init__(
        self,
        *,
        base_settings: Settings,
        trace_sink: TraceSink,
        base_llm_port: LlmPort | None,
        max_entries: int = 128,
    ) -> None:
        self._settings = base_settings
        self._trace_sink = trace_sink
        self._base_llm_port = base_llm_port
        self._max_entries = max(1, max_entries)
        self._entries: OrderedDict[tuple[str, str], _CachedLoop] = OrderedDict()

    async def _resolve_entry(
        self, *, tenant_id: UUID
    ) -> tuple[str, str, Settings, dict[str, ModelConfigMeta] | None]:
        """返回 (tenant_key, fingerprint, effective_settings, metas)。"""

        try:
            async with db_session(tenant_id=tenant_id) as session:
                metas = await load_global_model_meta(session)
                fingerprint = meta_fingerprint(metas)
                key = (str(tenant_id), fingerprint)
                if key in self._entries:
                    return key[0], key[1], self._settings, metas
                effective = await resolve_settings_from_session(
                    session, self._settings, metas
                )
            return key[0], key[1], effective, metas
        except Exception as exc:  # 配置读失败按 fail-closed 停用模型，绝不回落 .env
            logger.warning(
                "平台模型配置读取失败，按 fail-closed 停用全部模型：%s", type(exc).__name__
            )
            return (
                str(tenant_id),
                "config-unavailable",
                disabled_settings(self._settings),
                disabled_model_metas(),
            )

    async def _get_entry(
        self,
        *,
        tenant_key: str,
        fingerprint: str,
        effective: Settings,
        metas: dict[str, ModelConfigMeta] | None,
    ) -> _CachedLoop:
        key = (tenant_key, fingerprint)
        cached = self._entries.get(key)
        if cached is not None:
            self._entries.move_to_end(key)
            return cached

        llm_port: LlmPort | None
        owns_llm_port = False
        if metas is None:
            llm_port = self._base_llm_port
        else:
            llm_meta = metas.get("llm")
            if llm_meta is not None and llm_meta.status == "active":
                llm_port = build_llm_port(effective)
                owns_llm_port = llm_port is not None
            elif llm_meta is not None and llm_meta.status == "revoked":
                llm_port = None
            else:
                llm_port = self._base_llm_port
        try:
            orchestrator = build_chat_loop(
                effective, trace_sink=self._trace_sink, llm_port=llm_port
            )
        except Exception:
            if owns_llm_port:
                await _close_port(llm_port)
            raise
        entry = _CachedLoop(
            orchestrator=orchestrator, llm_port=llm_port, owns_llm_port=owns_llm_port
        )
        existing = self._entries.get(key)
        if existing is not None:
            # 并发首建竞态：另一个回合已装入同指纹条目；关闭本次多余端口并复用
            self._entries.move_to_end(key)
            if owns_llm_port:
                await _close_port(llm_port)
            return existing
        self._entries[key] = entry
        self._entries.move_to_end(key)
        # 同一租户的新指纹生效后，旧指纹条目不再复用；正在流式输出的旧回合
        # 保持到本轮结束再关闭，空闲旧条目立即回收（避免旧密钥端口长期驻留）。
        await self._retire_other_entries(tenant_key=tenant_key, keep_key=key)
        await self._evict_over_limit()
        return entry

    async def _close_entry(self, entry: _CachedLoop) -> None:
        if not entry.owns_llm_port or entry.closed:
            return
        entry.closed = True
        await _close_port(entry.llm_port)

    async def _retire_other_entries(self, *, tenant_key: str, keep_key: tuple[str, str]) -> None:
        for key, candidate in list(self._entries.items()):
            if key[0] != tenant_key or key == keep_key:
                continue
            self._entries.pop(key, None)
            candidate.retired = True
            if candidate.in_use == 0:
                await self._close_entry(candidate)

    async def _evict_over_limit(self) -> None:
        while len(self._entries) > self._max_entries:
            oldest_key, oldest = next(iter(self._entries.items()))
            if oldest.in_use > 0:
                # 最久未用条目仍在流式回合中：暂不驱逐，等其结束后的 finally
                # 再回收，避免关闭正在输出所用的 LLM 连接。
                return
            self._entries.pop(oldest_key)
            oldest.retired = True
            await self._close_entry(oldest)

    async def run(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        turn_id: UUID,
        message: str,
        conversation_id: UUID | None = None,
        permissions: frozenset[str],
        school_names: frozenset[str] = frozenset(),
        persist: bool = True,
    ) -> AsyncIterator[AgentEvent]:
        tenant_key, fingerprint, effective, metas = await self._resolve_entry(
            tenant_id=tenant_id
        )
        entry = await self._get_entry(
            tenant_key=tenant_key,
            fingerprint=fingerprint,
            effective=effective,
            metas=metas,
        )
        entry.in_use += 1
        try:
            async for event in entry.orchestrator.run(
                tenant_id=tenant_id,
                user_id=user_id,
                turn_id=turn_id,
                message=message,
                conversation_id=conversation_id,
                permissions=permissions,
                school_names=school_names,
                persist=persist,
            ):
                yield event
        finally:
            entry.in_use -= 1
            if entry.in_use == 0 and entry.retired:
                await self._close_entry(entry)
            await self._evict_over_limit()

    async def aclose(self) -> None:
        """关闭缓存中自有 LLM 端口（应用 shutdown 调用；不关闭注入的 base 端口）。"""

        entries = list(self._entries.values())
        self._entries.clear()
        for entry in entries:
            entry.retired = True
            if entry.in_use == 0:
                await self._close_entry(entry)