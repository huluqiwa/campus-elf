"""平台模型配置与密钥管理接口（M6-SAAS-01A）。

路径：`/api/v1/platform/model-configs`（全局作用域；租户级覆盖与通用配置在 01B）。
权限：读 `platform.config.view`，写 `platform.config.edit`（默认仅平台超管）。
安全：请求中的明文 `api_key` 用 `SecretStr` 承接，响应只输出掩码/是否有密钥；
每次写操作与审计在同一事务内，metadata 禁止明文与密文。
"""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.writer import append_audit
from app.auth.principal import Principal, require_permission
from app.config import get_settings
from app.config_center.errors import ConfigCenterError, ConfigVersionConflictError
from app.config_center.model_configs import (
    ModelConfigMutation,
    ModelConfigSnapshot,
    ensure_writable_model_type,
    list_model_configs,
    revoke_model_config,
    rollback_model_config,
    rotate_model_config,
    upsert_model_config,
)
from app.db.session import db_session
from app.security.encryption import SecretEncryptionError, decode_kek

router = APIRouter(prefix="/platform", tags=["platform"])

ConfigViewerDep = require_permission("platform.config.view", realm="platform")
ConfigEditorDep = require_permission("platform.config.edit", realm="platform")


class ModelConfigResponse(BaseModel):
    """模型配置当前状态（只含掩码与元数据，绝不含明文/密文）。"""

    model_type: str
    provider: str
    base_url: str | None
    model_name: str | None
    api_key_masked: str | None
    has_api_key: bool
    version: int
    status: str
    created_at: datetime | None
    reason: str | None


class ModelConfigWritePayload(BaseModel):
    """创建/修改非密钥字段；首次创建 LLM 必须带 api_key。"""

    provider: str | None = None
    base_url: str = Field(min_length=1, max_length=500)
    model_name: str = Field(min_length=1, max_length=200)
    api_key: SecretStr | None = None
    reason: str = Field(min_length=1, max_length=500)
    expected_version: int = Field(ge=0)


class ModelConfigRotatePayload(BaseModel):
    """轮换密钥：必须提供新 api_key 与理由。"""

    api_key: SecretStr
    reason: str = Field(min_length=1, max_length=500)
    expected_version: int = Field(ge=1)


class ModelConfigRevokePayload(BaseModel):
    """撤销当前生效配置。"""

    reason: str = Field(min_length=1, max_length=500)
    expected_version: int = Field(ge=1)


class ModelConfigRollbackPayload(BaseModel):
    """回滚到历史版本（生成新版本生效）。"""

    target_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=500)
    expected_version: int = Field(ge=1)


def _to_response(snapshot: ModelConfigSnapshot) -> ModelConfigResponse:
    return ModelConfigResponse(
        model_type=snapshot.model_type,
        provider=snapshot.provider,
        base_url=snapshot.base_url,
        model_name=snapshot.model_name,
        api_key_masked=snapshot.api_key_mask,
        has_api_key=snapshot.has_api_key,
        version=snapshot.version,
        status=snapshot.status,
        created_at=snapshot.created_at,
        reason=snapshot.reason,
    )


def _kek_bytes() -> bytes:
    try:
        return decode_kek(get_settings().encryption_kek)
    except SecretEncryptionError as exc:
        raise HTTPException(status_code=500, detail="配置加密密钥不可用") from exc


async def _append_model_config_audit(
    session: AsyncSession,
    *,
    mutation: ModelConfigMutation,
    actor_id: UUID,
    model_type: str,
    request_id: str | None,
    tenant_id: UUID | None = None,
) -> None:
    before = mutation.before
    after = mutation.after
    metadata: dict[str, object] = {
        "scope": after.scope,
        "model_type": model_type,
        "provider": after.provider,
        "version": after.version,
        "previous_version": before.version if before is not None else 0,
        "status": after.status,
        "previous_status": before.status if before is not None else "unconfigured",
        "has_api_key": after.has_api_key,
        "api_key_masked": after.api_key_mask,
        "previous_api_key_masked": before.api_key_mask if before is not None else None,
        "reason": after.reason,
    }
    if tenant_id is not None:
        metadata["tenant_id"] = str(tenant_id)
    resource_id = f"{after.scope}:{tenant_id or 'global'}:{model_type}"
    await append_audit(
        session,
        action=f"platform.model_config.{mutation.action}",
        resource_type="model_config",
        resource_id=resource_id,
        actor_realm="platform",
        actor_id=actor_id,
        tenant_id=tenant_id,
        result="success",
        metadata=metadata,
        request_id=request_id,
    )


def _raise_http(exc: ConfigCenterError) -> HTTPException:
    return HTTPException(status_code=exc.http_status, detail=exc.message)


async def _conflict_http(model_type: str, exc: ConfigVersionConflictError) -> HTTPException:
    """409 响应附带最新掩码快照，客户端可直接对齐版本而无需立即重查。"""

    async with db_session(platform=True) as session:
        snapshots = await list_model_configs(session, scope="global")
    current = next((item for item in snapshots if item.model_type == model_type), None)
    detail: dict[str, object] = {"code": exc.code, "message": exc.message}
    if current is not None:
        detail["current"] = _to_response(current).model_dump(mode="json")
    return HTTPException(status_code=exc.http_status, detail=detail)


@router.get("/model-configs", response_model=list[ModelConfigResponse])
async def list_platform_model_configs(
    viewer: Annotated[Principal, ConfigViewerDep],
    model_type: str | None = None,
) -> list[ModelConfigResponse]:
    """列出全局模型配置的当前状态（无记录返回 unconfigured）。"""

    del viewer
    try:
        if model_type is not None:
            ensure_writable_model_type(model_type)
        async with db_session(platform=True) as session:
            snapshots = await list_model_configs(session, scope="global")
    except ConfigCenterError as exc:
        raise _raise_http(exc) from exc
    if model_type is not None:
        snapshots = [item for item in snapshots if item.model_type == model_type]
    return [_to_response(item) for item in snapshots]


@router.put("/model-configs/{model_type}", response_model=ModelConfigResponse)
async def put_platform_model_config(
    model_type: str,
    payload: ModelConfigWritePayload,
    request: Request,
    editor: Annotated[Principal, ConfigEditorDep],
) -> ModelConfigResponse:
    """创建模型配置或修改非密钥字段（乐观锁 + 必填理由 + 同事务审计）。"""

    try:
        async with db_session(platform=True) as session:
            mutation = await upsert_model_config(
                session,
                model_type=model_type,
                provider=payload.provider,
                base_url=payload.base_url,
                model_name=payload.model_name,
                api_key=payload.api_key.get_secret_value() if payload.api_key is not None else None,
                reason=payload.reason,
                expected_version=payload.expected_version,
                actor_id=editor.user_id,
                kek=_kek_bytes(),
            )
            await _append_model_config_audit(
                session,
                mutation=mutation,
                actor_id=editor.user_id,
                model_type=model_type,
                request_id=getattr(request.state, "request_id", None),
            )
    except ConfigVersionConflictError as exc:
        raise await _conflict_http(model_type, exc) from exc
    except ConfigCenterError as exc:
        raise _raise_http(exc) from exc
    return _to_response(mutation.after)


@router.post("/model-configs/{model_type}/rotate", response_model=ModelConfigResponse)
async def rotate_platform_model_config(
    model_type: str,
    payload: ModelConfigRotatePayload,
    request: Request,
    editor: Annotated[Principal, ConfigEditorDep],
) -> ModelConfigResponse:
    """轮换模型密钥（旧版本立即退出使用）。"""

    try:
        async with db_session(platform=True) as session:
            mutation = await rotate_model_config(
                session,
                model_type=model_type,
                api_key=payload.api_key.get_secret_value(),
                reason=payload.reason,
                expected_version=payload.expected_version,
                actor_id=editor.user_id,
                kek=_kek_bytes(),
            )
            await _append_model_config_audit(
                session,
                mutation=mutation,
                actor_id=editor.user_id,
                model_type=model_type,
                request_id=getattr(request.state, "request_id", None),
            )
    except ConfigVersionConflictError as exc:
        raise await _conflict_http(model_type, exc) from exc
    except ConfigCenterError as exc:
        raise _raise_http(exc) from exc
    return _to_response(mutation.after)


@router.post("/model-configs/{model_type}/revoke", response_model=ModelConfigResponse)
async def revoke_platform_model_config(
    model_type: str,
    payload: ModelConfigRevokePayload,
    request: Request,
    editor: Annotated[Principal, ConfigEditorDep],
) -> ModelConfigResponse:
    """撤销当前生效模型配置（fail-closed）。"""

    try:
        async with db_session(platform=True) as session:
            mutation = await revoke_model_config(
                session,
                model_type=model_type,
                reason=payload.reason,
                expected_version=payload.expected_version,
                actor_id=editor.user_id,
            )
            await _append_model_config_audit(
                session,
                mutation=mutation,
                actor_id=editor.user_id,
                model_type=model_type,
                request_id=getattr(request.state, "request_id", None),
            )
    except ConfigVersionConflictError as exc:
        raise await _conflict_http(model_type, exc) from exc
    except ConfigCenterError as exc:
        raise _raise_http(exc) from exc
    return _to_response(mutation.after)


@router.post("/model-configs/{model_type}/rollback", response_model=ModelConfigResponse)
async def rollback_platform_model_config(
    model_type: str,
    payload: ModelConfigRollbackPayload,
    request: Request,
    editor: Annotated[Principal, ConfigEditorDep],
) -> ModelConfigResponse:
    """回滚到历史版本（生成新的 active 版本）。"""

    try:
        async with db_session(platform=True) as session:
            mutation = await rollback_model_config(
                session,
                model_type=model_type,
                target_version=payload.target_version,
                reason=payload.reason,
                expected_version=payload.expected_version,
                actor_id=editor.user_id,
            )
            await _append_model_config_audit(
                session,
                mutation=mutation,
                actor_id=editor.user_id,
                model_type=model_type,
                request_id=getattr(request.state, "request_id", None),
            )
    except ConfigVersionConflictError as exc:
        raise await _conflict_http(model_type, exc) from exc
    except ConfigCenterError as exc:
        raise _raise_http(exc) from exc
    return _to_response(mutation.after)