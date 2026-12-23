"""模型配置版本状态机与平台读写服务（M6-SAAS-01A）。

所有写入：
- 先取事务级 advisory lock（同一作用域 + 模型类型串行），再用 `expected_version`
  做乐观锁校验；
- 新版本追加不可变行：旧 active → `superseded`，新行 `version+1` 为 `active`；
- 撤销把当前 active 置 `revoked`（版本不变，运行时 fail-closed）；
- 回滚只能回滚到 `superseded` 历史版本（`revoked` 密钥永不复用），生成新版本；
- 返回快照只含掩码与元数据，不携带 `api_key_enc` 或明文。
"""

from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config_center.catalog import (
    MODEL_TYPE_DEFINITIONS,
    RESERVED_MODEL_TYPES,
    WRITABLE_MODEL_TYPES,
)
from app.config_center.errors import (
    ConfigCenterError,
    ConfigStateError,
    ConfigValidationError,
    ConfigVersionConflictError,
    ModelConfigNotFoundError,
    ReservedModelTypeError,
    UnknownModelTypeError,
)
from app.db.models.config_center import ModelConfig
from app.db.models.tenant import Tenant
from app.security.encryption import (
    encrypt_model_secret,
    mask_model_secret,
    model_config_aad,
)

_REASON_MAX = 500
_BASE_URL_MAX = 500
_MODEL_NAME_MAX = 200
_API_KEY_MAX = 4096


@dataclass(frozen=True, slots=True)
class ModelConfigSnapshot:
    """可安全返回给 API/审计的配置快照（不含密文与明文）。"""

    id: UUID | None
    scope: str
    tenant_id: UUID | None
    model_type: str
    provider: str
    base_url: str | None
    model_name: str | None
    api_key_mask: str | None
    has_api_key: bool
    version: int
    status: str
    created_by: UUID | None
    created_at: datetime | None
    reason: str | None


@dataclass(frozen=True, slots=True)
class ModelConfigMutation:
    """一次模型配置写入的结果（供路由写审计，metadata 由快照派生）。"""

    action: str
    before: ModelConfigSnapshot | None
    after: ModelConfigSnapshot


def ensure_writable_model_type(model_type: str) -> None:
    """校验模型类型可写；预留 vlm 与未知类型分别给出明确错误。"""

    if model_type in RESERVED_MODEL_TYPES:
        raise ReservedModelTypeError()
    if model_type not in MODEL_TYPE_DEFINITIONS:
        raise UnknownModelTypeError()


def _normalize_reason(reason: str) -> str:
    normalized = reason.strip()
    if not normalized:
        raise ConfigValidationError("变更理由不能为空")
    if len(normalized) > _REASON_MAX:
        raise ConfigValidationError(f"变更理由不能超过 {_REASON_MAX} 字")
    return normalized


def normalize_base_url(value: str) -> str:
    """校验并归一化模型服务地址（禁止在 URL 中夹带账号口令/查询串）。"""

    normalized = value.strip()
    if not normalized:
        raise ConfigValidationError("base_url 不能为空")
    if len(normalized) > _BASE_URL_MAX:
        raise ConfigValidationError(f"base_url 不能超过 {_BASE_URL_MAX} 字符")
    if any(ch.isspace() for ch in normalized):
        raise ConfigValidationError("base_url 不能包含空白字符")
    parsed = urlsplit(normalized)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ConfigValidationError("base_url 必须是 http/https 地址")
    if parsed.hostname is None:
        raise ConfigValidationError("base_url 缺少主机名")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ConfigValidationError("base_url 端口非法") from exc
    if parsed.username is not None or parsed.password is not None:
        raise ConfigValidationError("base_url 不能包含账号或口令")
    if parsed.query or parsed.fragment:
        raise ConfigValidationError("base_url 不能包含查询串或片段")
    return normalized.rstrip("/")


def normalize_model_name(value: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ConfigValidationError("model_name 不能为空")
    if len(normalized) > _MODEL_NAME_MAX:
        raise ConfigValidationError(f"model_name 不能超过 {_MODEL_NAME_MAX} 字符")
    return normalized


def normalize_api_key(value: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ConfigValidationError("api_key 不能为空")
    if len(normalized) > _API_KEY_MAX:
        raise ConfigValidationError(f"api_key 不能超过 {_API_KEY_MAX} 字符")
    if any(ch.isspace() for ch in normalized):
        raise ConfigValidationError("api_key 不能包含空白字符")
    return normalized


def _snapshot(row: ModelConfig) -> ModelConfigSnapshot:
    return ModelConfigSnapshot(
        id=row.id,
        scope=row.scope,
        tenant_id=row.tenant_id,
        model_type=row.model_type,
        provider=row.provider,
        base_url=row.base_url,
        model_name=row.model_name,
        api_key_mask=row.api_key_mask,
        has_api_key=row.api_key_enc is not None,
        version=row.version,
        status=row.status,
        created_by=row.created_by,
        created_at=row.created_at,
        reason=row.reason,
    )


def _unconfigured_snapshot(model_type: str, *, scope: str, tenant_id: UUID | None) -> ModelConfigSnapshot:
    definition = MODEL_TYPE_DEFINITIONS[model_type]
    return ModelConfigSnapshot(
        id=None,
        scope=scope,
        tenant_id=tenant_id,
        model_type=model_type,
        provider=definition.provider,
        base_url=None,
        model_name=None,
        api_key_mask=None,
        has_api_key=False,
        version=0,
        status="unconfigured",
        created_by=None,
        created_at=None,
        reason=None,
    )


def _scope_conditions(
    *, scope: str, tenant_id: UUID | None
) -> tuple[ColumnElement[bool], ...]:
    if scope == "global":
        return (ModelConfig.scope == "global", ModelConfig.tenant_id.is_(None))
    if scope == "tenant":
        if tenant_id is None:
            raise ConfigValidationError("租户作用域必须指定 tenant_id")
        return (ModelConfig.scope == "tenant", ModelConfig.tenant_id == tenant_id)
    raise ConfigValidationError("未支持的配置作用域")


async def _ensure_tenant_exists(session: AsyncSession, tenant_id: UUID) -> None:
    exists = await session.scalar(select(Tenant.id).where(Tenant.id == tenant_id))
    if exists is None:
        raise ConfigCenterError("目标租户不存在", http_status=404, code="TENANT_NOT_FOUND")


async def _acquire_lock(
    session: AsyncSession, *, scope: str, tenant_id: UUID | None, model_type: str
) -> None:
    key = f"model_config:{scope}:{tenant_id or 'global'}:{model_type}"
    await session.execute(
        text("select pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key}
    )


async def _latest_row(
    session: AsyncSession,
    *,
    scope: str,
    tenant_id: UUID | None,
    model_type: str,
    for_update: bool = False,
) -> ModelConfig | None:
    stmt = (
        select(ModelConfig)
        .where(*_scope_conditions(scope=scope, tenant_id=tenant_id))
        .where(ModelConfig.model_type == model_type)
        .order_by(ModelConfig.version.desc())
        .limit(1)
    )
    if for_update:
        stmt = stmt.with_for_update()
    return await session.scalar(stmt)


async def list_model_configs(
    session: AsyncSession, *, scope: str = "global", tenant_id: UUID | None = None
) -> list[ModelConfigSnapshot]:
    """按代码声明的模型类型顺序返回当前状态（无记录 = unconfigured）。"""

    if scope == "tenant":
        if tenant_id is None:
            raise ConfigValidationError("租户作用域必须指定 tenant_id")
        await _ensure_tenant_exists(session, tenant_id)
    elif scope != "global":
        raise ConfigValidationError("未支持的配置作用域")
    stmt = (
        select(ModelConfig)
        .where(*_scope_conditions(scope=scope, tenant_id=tenant_id))
        .order_by(ModelConfig.model_type, ModelConfig.version.desc())
    )
    rows = (await session.scalars(stmt)).all()
    latest: dict[str, ModelConfig] = {}
    for row in rows:
        latest.setdefault(row.model_type, row)
    result: list[ModelConfigSnapshot] = []
    for model_type in WRITABLE_MODEL_TYPES:
        latest_row = latest.get(model_type)
        if latest_row is None or latest_row.status == "superseded":
            result.append(_unconfigured_snapshot(model_type, scope=scope, tenant_id=tenant_id))
        else:
            result.append(_snapshot(latest_row))
    return result


def _check_expected_version(latest: ModelConfig | None, expected_version: int) -> None:
    current_version = latest.version if latest is not None else 0
    if expected_version != current_version:
        raise ConfigVersionConflictError()


async def _write_new_version(
    session: AsyncSession,
    *,
    scope: str,
    tenant_id: UUID | None,
    model_type: str,
    provider: str,
    base_url: str,
    model_name: str,
    api_key_enc: str | None,
    api_key_mask: str | None,
    version: int,
    created_by: UUID,
    reason: str,
    latest: ModelConfig | None,
) -> ModelConfig:
    if latest is not None and latest.status == "active":
        latest.status = "superseded"
        await session.flush()
    row = ModelConfig(
        id=uuid4(),
        scope=scope,
        tenant_id=tenant_id,
        model_type=model_type,
        provider=provider,
        base_url=base_url,
        model_name=model_name,
        api_key_enc=api_key_enc,
        api_key_mask=api_key_mask,
        version=version,
        status="active",
        created_by=created_by,
        reason=reason,
    )
    session.add(row)
    await session.flush()
    return row


async def upsert_model_config(
    session: AsyncSession,
    *,
    model_type: str,
    base_url: str,
    model_name: str,
    api_key: str | None,
    reason: str,
    expected_version: int,
    actor_id: UUID,
    kek: bytes,
    provider: str | None = None,
    scope: str = "global",
    tenant_id: UUID | None = None,
) -> ModelConfigMutation:
    """创建模型配置或修改非密钥字段（显式换密钥必须走 `rotate_model_config`）。"""

    ensure_writable_model_type(model_type)
    definition = MODEL_TYPE_DEFINITIONS[model_type]
    if provider is not None and provider != definition.provider:
        raise ConfigValidationError(
            f"{model_type} 的 provider 必须是 {definition.provider}"
        )
    if scope == "global" and tenant_id is not None:
        raise ConfigValidationError("全局配置不能指定 tenant_id")
    if scope == "tenant" and tenant_id is None:
        raise ConfigValidationError("租户作用域必须指定 tenant_id")
    if scope not in {"global", "tenant"}:
        raise ConfigValidationError("未支持的配置作用域")

    normalized_reason = _normalize_reason(reason)
    normalized_url = normalize_base_url(base_url)
    normalized_model = normalize_model_name(model_name)
    normalized_key = normalize_api_key(api_key) if api_key is not None else None
    if expected_version < 0:
        raise ConfigValidationError("expected_version 不能为负数")

    if scope == "tenant":
        if tenant_id is None:
            raise ConfigValidationError("租户作用域必须指定 tenant_id")
        await _ensure_tenant_exists(session, tenant_id)
    await _acquire_lock(session, scope=scope, tenant_id=tenant_id, model_type=model_type)
    latest = await _latest_row(
        session, scope=scope, tenant_id=tenant_id, model_type=model_type, for_update=True
    )
    _check_expected_version(latest, expected_version)
    before = _snapshot(latest) if latest is not None else None

    api_key_enc: str | None
    api_key_mask: str | None
    if latest is not None and latest.status == "active":
        if normalized_key is not None:
            raise ConfigValidationError("修改模型配置请使用轮换接口更换密钥")
        api_key_enc = latest.api_key_enc
        api_key_mask = latest.api_key_mask
    else:
        if definition.api_key_required and normalized_key is None:
            raise ConfigValidationError(f"{model_type} 模型必须提供 api_key")
        if normalized_key is None:
            api_key_enc = None
            api_key_mask = None
        else:
            aad = model_config_aad(
                scope=scope, tenant_id=tenant_id, model_type=model_type
            )
            api_key_enc = encrypt_model_secret(normalized_key, kek=kek, aad=aad)
            api_key_mask = mask_model_secret(normalized_key)

    next_version = (latest.version + 1) if latest is not None else 1
    row = await _write_new_version(
        session,
        scope=scope,
        tenant_id=tenant_id,
        model_type=model_type,
        provider=definition.provider,
        base_url=normalized_url,
        model_name=normalized_model,
        api_key_enc=api_key_enc,
        api_key_mask=api_key_mask,
        version=next_version,
        created_by=actor_id,
        reason=normalized_reason,
        latest=latest,
    )
    return ModelConfigMutation(action="updated", before=before, after=_snapshot(row))


async def rotate_model_config(
    session: AsyncSession,
    *,
    model_type: str,
    api_key: str,
    reason: str,
    expected_version: int,
    actor_id: UUID,
    kek: bytes,
    scope: str = "global",
    tenant_id: UUID | None = None,
) -> ModelConfigMutation:
    """轮换模型密钥：仅 active 可换；新密钥新版本，旧版本退出使用。"""

    ensure_writable_model_type(model_type)
    definition = MODEL_TYPE_DEFINITIONS[model_type]
    if scope == "tenant" and tenant_id is None:
        raise ConfigValidationError("租户作用域必须指定 tenant_id")
    if scope == "global" and tenant_id is not None:
        raise ConfigValidationError("全局配置不能指定 tenant_id")
    normalized_reason = _normalize_reason(reason)
    normalized_key = normalize_api_key(api_key)
    if scope == "tenant":
        if tenant_id is None:
            raise ConfigValidationError("租户作用域必须指定 tenant_id")
        await _ensure_tenant_exists(session, tenant_id)
    await _acquire_lock(session, scope=scope, tenant_id=tenant_id, model_type=model_type)
    latest = await _latest_row(
        session, scope=scope, tenant_id=tenant_id, model_type=model_type, for_update=True
    )
    if latest is None:
        raise ModelConfigNotFoundError()
    if latest.status != "active":
        raise ConfigStateError("仅生效中的模型配置可以轮换密钥")
    _check_expected_version(latest, expected_version)
    before = _snapshot(latest)
    aad = model_config_aad(scope=scope, tenant_id=tenant_id, model_type=model_type)
    api_key_enc = encrypt_model_secret(normalized_key, kek=kek, aad=aad)
    api_key_mask = mask_model_secret(normalized_key)
    row = await _write_new_version(
        session,
        scope=scope,
        tenant_id=tenant_id,
        model_type=model_type,
        provider=definition.provider,
        base_url=latest.base_url,
        model_name=latest.model_name,
        api_key_enc=api_key_enc,
        api_key_mask=api_key_mask,
        version=latest.version + 1,
        created_by=actor_id,
        reason=normalized_reason,
        latest=latest,
    )
    return ModelConfigMutation(action="rotated", before=before, after=_snapshot(row))


async def revoke_model_config(
    session: AsyncSession,
    *,
    model_type: str,
    reason: str,
    expected_version: int,
    actor_id: UUID,
    scope: str = "global",
    tenant_id: UUID | None = None,
) -> ModelConfigMutation:
    """撤销当前生效配置（状态置 revoked，运行时 fail-closed，不回退 `.env`）。"""

    ensure_writable_model_type(model_type)
    if scope == "tenant" and tenant_id is None:
        raise ConfigValidationError("租户作用域必须指定 tenant_id")
    if scope == "global" and tenant_id is not None:
        raise ConfigValidationError("全局配置不能指定 tenant_id")
    normalized_reason = _normalize_reason(reason)
    if scope == "tenant":
        if tenant_id is None:
            raise ConfigValidationError("租户作用域必须指定 tenant_id")
        await _ensure_tenant_exists(session, tenant_id)
    await _acquire_lock(session, scope=scope, tenant_id=tenant_id, model_type=model_type)
    latest = await _latest_row(
        session, scope=scope, tenant_id=tenant_id, model_type=model_type, for_update=True
    )
    if latest is None:
        raise ModelConfigNotFoundError()
    if latest.status != "active":
        raise ConfigStateError("仅生效中的模型配置可以撤销")
    _check_expected_version(latest, expected_version)
    before = _snapshot(latest)
    latest.status = "revoked"
    # 保留密文供审计追溯；版本号不变（内容未变，状态变化），
    # 之后恢复必须重新提供新密钥或回滚到更早的 superseded 版本。
    latest.reason = normalized_reason
    latest.created_by = actor_id
    await session.flush()
    return ModelConfigMutation(action="revoked", before=before, after=_snapshot(latest))


async def rollback_model_config(
    session: AsyncSession,
    *,
    model_type: str,
    target_version: int,
    reason: str,
    expected_version: int,
    actor_id: UUID,
    scope: str = "global",
    tenant_id: UUID | None = None,
) -> ModelConfigMutation:
    """回滚到历史 `superseded` 版本：生成新的 active 版本（版本号 +1）。"""

    ensure_writable_model_type(model_type)
    if scope == "tenant" and tenant_id is None:
        raise ConfigValidationError("租户作用域必须指定 tenant_id")
    if scope == "global" and tenant_id is not None:
        raise ConfigValidationError("全局配置不能指定 tenant_id")
    if target_version < 1:
        raise ConfigValidationError("target_version 必须为正整数")
    normalized_reason = _normalize_reason(reason)
    if scope == "tenant":
        if tenant_id is None:
            raise ConfigValidationError("租户作用域必须指定 tenant_id")
        await _ensure_tenant_exists(session, tenant_id)
    await _acquire_lock(session, scope=scope, tenant_id=tenant_id, model_type=model_type)
    latest = await _latest_row(
        session, scope=scope, tenant_id=tenant_id, model_type=model_type, for_update=True
    )
    if latest is None:
        raise ModelConfigNotFoundError()
    _check_expected_version(latest, expected_version)
    target = await session.scalar(
        select(ModelConfig).where(
            *_scope_conditions(scope=scope, tenant_id=tenant_id),
            ModelConfig.model_type == model_type,
            ModelConfig.version == target_version,
        )
    )
    if target is None:
        raise ConfigValidationError("目标历史版本不存在")
    if target.status != "superseded":
        raise ConfigStateError("只能回滚到已被替换的历史版本（不能回滚到当前版本或已撤销版本）")
    before = _snapshot(latest)
    row = await _write_new_version(
        session,
        scope=scope,
        tenant_id=tenant_id,
        model_type=model_type,
        provider=target.provider,
        base_url=target.base_url,
        model_name=target.model_name,
        api_key_enc=target.api_key_enc,
        api_key_mask=target.api_key_mask,
        version=latest.version + 1,
        created_by=actor_id,
        reason=normalized_reason,
        latest=latest,
    )
    return ModelConfigMutation(action="rolled_back", before=before, after=_snapshot(row))