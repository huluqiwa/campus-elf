"""模型配置运行时解析与 Settings 叠层（M6-SAAS-01A）。

口径（简报 D3/D4）：
- 全局 active 配置覆盖 `.env`；没有任何数据库记录 → 继续用 `.env` 现状；
- 最新状态为 `revoked` → 该模型类型 fail-closed（Settings 叠层为空 URL/空 key），
  绝不再回落 `.env`；
- 解密/密文损坏 → 同样 fail-closed（不把旧 `.env` 密钥当兜底）；
- 租户运行时用租户连接读取，RLS 只放行全局行与本校行（01A 只读全局；租户
  覆盖在 01B 接入）。
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.config_center.catalog import MODEL_TYPE_DEFINITIONS, WRITABLE_MODEL_TYPES
from app.config_center.errors import ModelConfigResolutionError
from app.db.models.config_center import ModelConfig
from app.db.session import db_session
from app.security.encryption import (
    SecretDecryptError,
    SecretEncryptionError,
    decode_kek,
    decrypt_model_secret,
    model_config_aad,
)

logger = logging.getLogger(__name__)

_ENV_MODEL_NAMES = {
    "embedding": "bge-m3",
    "rerank": "bge-reranker-v2-m3",
}


@dataclass(frozen=True, slots=True)
class ModelConfigMeta:
    """当前可见的全局模型配置元数据（不含密文，用于缓存指纹）。"""

    model_type: str
    status: str  # active / revoked / unconfigured
    config_id: UUID | None = None
    version: int | None = None
    provider: str | None = None
    base_url: str | None = None
    model_name: str | None = None
    api_key_mask: str | None = None

    def fingerprint_part(self) -> str:
        return "|".join(
            (
                self.model_type,
                self.status,
                str(self.config_id or "-"),
                str(self.version or 0),
                self.provider or "",
                self.base_url or "",
                self.model_name or "",
                self.api_key_mask or "",
            )
        )


def meta_fingerprint(metas: Mapping[str, ModelConfigMeta]) -> str:
    """把各模型类型元数据拼成缓存指纹（配置版本变化即指纹变化）。"""

    return ";".join(
        metas[model_type].fingerprint_part()
        if model_type in metas
        else f"{model_type}:unconfigured"
        for model_type in WRITABLE_MODEL_TYPES
    )


def _default_meta(model_type: str) -> ModelConfigMeta:
    definition = MODEL_TYPE_DEFINITIONS[model_type]
    return ModelConfigMeta(
        model_type=model_type,
        status="unconfigured",
        provider=definition.provider,
    )


async def load_global_model_meta(session: AsyncSession) -> dict[str, ModelConfigMeta]:
    """读取全局作用域每类模型最新 active/revoked 元数据（不取密文）。"""

    rows = (
        await session.execute(
            text(
                """
                select distinct on (model_type)
                    model_type, id, version, status, provider, base_url, model_name, api_key_mask
                from model_configs
                where scope = 'global' and status in ('active', 'revoked')
                order by model_type, version desc
                """
            )
        )
    ).mappings()
    metas = {model_type: _default_meta(model_type) for model_type in WRITABLE_MODEL_TYPES}
    for row in rows:
        model_type = str(row["model_type"])
        if model_type not in metas:
            continue
        metas[model_type] = ModelConfigMeta(
            model_type=model_type,
            status=str(row["status"]),
            config_id=row["id"],
            version=int(row["version"]),
            provider=str(row["provider"]),
            base_url=str(row["base_url"]),
            model_name=str(row["model_name"]),
            api_key_mask=str(row["api_key_mask"]) if row["api_key_mask"] is not None else None,
        )
    return metas


@dataclass(frozen=True, slots=True)
class ResolvedModelConfig:
    """运行时生效的模型配置（明文 key 只保存在进程内存，repr 不泄露）。"""

    model_type: str
    source: str  # db / env / disabled
    provider: str
    base_url: str
    model_name: str
    api_key: SecretStr | None = field(default=None, repr=False)
    version: int | None = None
    config_id: UUID | None = None
    disabled_reason: str | None = None


def _disabled_config(model_type: str, meta: ModelConfigMeta | None = None) -> ResolvedModelConfig:
    definition = MODEL_TYPE_DEFINITIONS[model_type]
    return ResolvedModelConfig(
        model_type=model_type,
        source="disabled",
        provider=definition.provider,
        base_url="",
        model_name="",
        version=meta.version if meta is not None else None,
        config_id=meta.config_id if meta is not None else None,
        disabled_reason=meta.status if meta is not None else "unavailable",
    )


def _env_config(model_type: str, settings: Settings) -> ResolvedModelConfig:
    definition = MODEL_TYPE_DEFINITIONS[model_type]
    if model_type == "llm":
        return ResolvedModelConfig(
            model_type=model_type,
            source="env",
            provider=definition.provider,
            base_url=getattr(settings, "llm_base_url", None) or "",
            model_name=getattr(settings, "llm_model", None) or "",
            api_key=getattr(settings, "llm_api_key", None),
        )
    if model_type == "embedding":
        return ResolvedModelConfig(
            model_type=model_type,
            source="env",
            provider=definition.provider,
            base_url=getattr(settings, "tei_embed_url", None) or "",
            model_name=_ENV_MODEL_NAMES["embedding"],
            api_key=getattr(settings, "tei_embed_api_key", None),
        )
    return ResolvedModelConfig(
        model_type=model_type,
        source="env",
        provider=definition.provider,
        base_url=getattr(settings, "tei_rerank_url", None) or "",
        model_name=_ENV_MODEL_NAMES["rerank"],
        api_key=getattr(settings, "tei_rerank_api_key", None),
    )


async def resolve_global_model_config(
    session: AsyncSession,
    *,
    model_type: str,
    settings: Settings,
    meta: ModelConfigMeta | None = None,
) -> ResolvedModelConfig:
    """解析一个模型类型的全局生效配置；解密失败抛 `ModelConfigResolutionError`。"""

    if meta is None:
        metas = await load_global_model_meta(session)
        meta = metas.get(model_type) or _default_meta(model_type)
    if meta.status == "unconfigured":
        return _env_config(model_type, settings)
    if meta.status == "revoked":
        return _disabled_config(model_type, meta)
    if meta.status != "active" or meta.config_id is None:
        raise ModelConfigResolutionError(model_type, "MODEL_CONFIG_STATE_UNKNOWN")
    row = await session.scalar(
        select(ModelConfig).where(
            ModelConfig.id == meta.config_id,
            ModelConfig.scope == "global",
            ModelConfig.model_type == model_type,
            ModelConfig.status == "active",
        )
    )
    if row is None:
        raise ModelConfigResolutionError(model_type, "MODEL_CONFIG_NOT_ACTIVE")
    api_key: SecretStr | None = None
    if row.api_key_enc is not None:
        try:
            kek = decode_kek(settings.encryption_kek)
            aad = model_config_aad(scope="global", tenant_id=None, model_type=model_type)
            plaintext = decrypt_model_secret(row.api_key_enc, kek=kek, aad=aad)
        except (SecretEncryptionError, SecretDecryptError) as exc:
            raise ModelConfigResolutionError(
                model_type, "MODEL_CONFIG_DECRYPT_FAILED"
            ) from exc
        api_key = SecretStr(plaintext)
    elif MODEL_TYPE_DEFINITIONS[model_type].api_key_required:
        raise ModelConfigResolutionError(model_type, "MODEL_CONFIG_KEY_MISSING")
    return ResolvedModelConfig(
        model_type=model_type,
        source="db",
        provider=row.provider,
        base_url=row.base_url,
        model_name=row.model_name,
        api_key=api_key,
        version=row.version,
        config_id=row.id,
    )


def apply_model_overlay(
    settings: Settings, resolved: Mapping[str, ResolvedModelConfig]
) -> Settings:
    """把解析结果叠到 Settings 副本（原 Settings 不可变，不污染全局缓存）。"""

    overlay: dict[str, object] = {}
    for model_type in WRITABLE_MODEL_TYPES:
        item = resolved.get(model_type)
        if item is None or item.source == "env":
            continue
        if model_type == "llm":
            if item.source == "db":
                overlay["llm_api_key"] = item.api_key
                overlay["llm_base_url"] = item.base_url
                overlay["llm_model"] = item.model_name
            else:
                overlay["llm_api_key"] = None
                overlay["llm_base_url"] = None
                overlay["llm_model"] = None
        elif model_type == "embedding":
            if item.source == "db":
                overlay["tei_embed_url"] = item.base_url
                overlay["tei_embed_api_key"] = item.api_key
            else:
                overlay["tei_embed_url"] = ""
                overlay["tei_embed_api_key"] = None
        elif model_type == "rerank":
            if item.source == "db":
                overlay["tei_rerank_url"] = item.base_url
                overlay["tei_rerank_api_key"] = item.api_key
            else:
                overlay["tei_rerank_url"] = ""
                overlay["tei_rerank_api_key"] = None
    if not overlay:
        return settings
    return settings.model_copy(update=overlay)


def disabled_settings(settings: Settings) -> Settings:
    """所有模型类型按 fail-closed 停用（数据库不可读时使用，绝不回落 `.env`）。"""

    resolved = {
        model_type: ResolvedModelConfig(
            model_type=model_type,
            source="disabled",
            provider=MODEL_TYPE_DEFINITIONS[model_type].provider,
            base_url="",
            model_name="",
            disabled_reason="unavailable",
        )
        for model_type in WRITABLE_MODEL_TYPES
    }
    return apply_model_overlay(settings, resolved)


def disabled_model_metas() -> dict[str, ModelConfigMeta]:
    """所有模型类型标记为不可用（与 `disabled_settings` 配套的缓存指纹）。"""

    return {
        model_type: ModelConfigMeta(
            model_type=model_type,
            status="revoked",
            provider=MODEL_TYPE_DEFINITIONS[model_type].provider,
        )
        for model_type in WRITABLE_MODEL_TYPES
    }


async def resolve_settings_from_session(
    session: AsyncSession,
    settings: Settings,
    metas: Mapping[str, ModelConfigMeta] | None = None,
) -> Settings:
    """在已有租户/平台会话内解析三类模型配置并叠层。"""

    if metas is None:
        metas = await load_global_model_meta(session)
    resolved: dict[str, ResolvedModelConfig] = {}
    for model_type in WRITABLE_MODEL_TYPES:
        try:
            resolved[model_type] = await resolve_global_model_config(
                session,
                model_type=model_type,
                settings=settings,
                meta=metas.get(model_type),
            )
        except ModelConfigResolutionError as exc:
            # 密钥损坏/状态异常：该模型类型 fail-closed，不回落 .env
            logger.warning(
                "模型配置不可用（fail-closed）：type=%s code=%s",
                exc.model_type,
                exc.code,
            )
            resolved[model_type] = _disabled_config(model_type, metas.get(model_type))
    return apply_model_overlay(settings, resolved)


async def resolve_effective_settings_for_tenant(
    tenant_id: UUID, *, settings: Settings | None = None
) -> Settings:
    """运行时入口：用租户连接读取全局模型配置并叠层（01A 无租户覆盖）。"""

    base_settings = settings or get_settings()
    async with db_session(tenant_id=tenant_id) as session:
        metas = await load_global_model_meta(session)
        return await resolve_settings_from_session(session, base_settings, metas)