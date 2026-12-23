"""平台配置中心：模型配置版本表（M6-SAAS-01A）。

`model_configs` 是**平台侧写入、租户侧只读**的混合作用域表：

- 每行是一个版本记录（`active` / `superseded` / `revoked`）；历史密钥不被覆盖，
  同一作用域 + 模型类型最多一条 `active`（两个局部唯一索引保证）；
- 密钥只存信封密文 `api_key_enc` 与不可逆掩码 `api_key_mask`，明文只存在于
  写入请求与运行时解密后的内存；
- 租户角色只有 SELECT 权限，RLS 策略限制为「全局行 + 本校行」；平台角色在
  `app.platform_context = 'on'` 时可读写。

`vlm` 在 CHECK 中预留但 SAAS-01A 不开放写入（当前无 VLM 调用方，避免假开关）。
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ModelConfig(Base):
    """模型配置的一条版本记录（全局或租户覆盖）。"""

    __tablename__ = "model_configs"
    __table_args__ = (
        PrimaryKeyConstraint("id"),
        CheckConstraint("scope IN ('global', 'tenant')", name="scope_valid"),
        CheckConstraint(
            "(scope = 'global' AND tenant_id IS NULL)"
            " OR (scope = 'tenant' AND tenant_id IS NOT NULL)",
            name="scope_tenant_consistent",
        ),
        CheckConstraint(
            "model_type IN ('llm', 'embedding', 'rerank', 'vlm')",
            name="model_type_valid",
        ),
        CheckConstraint(
            "provider IN ('openai_compat', 'tei')", name="provider_valid"
        ),
        CheckConstraint(
            "(model_type IN ('llm', 'vlm') AND provider = 'openai_compat')"
            " OR (model_type IN ('embedding', 'rerank') AND provider = 'tei')",
            name="model_type_provider_consistent",
        ),
        CheckConstraint("status IN ('active', 'superseded', 'revoked')", name="status_valid"),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint(
            "reason IS NOT NULL AND length(btrim(reason)) > 0", name="reason_required"
        ),
        CheckConstraint("length(btrim(base_url)) > 0", name="base_url_required"),
        CheckConstraint("length(btrim(model_name)) > 0", name="model_name_required"),
        CheckConstraint(
            "(api_key_enc IS NULL AND api_key_mask IS NULL)"
            " OR (api_key_enc IS NOT NULL AND api_key_mask IS NOT NULL)",
            name="api_key_fields_consistent",
        ),
        CheckConstraint(
            "model_type IN ('embedding', 'rerank') OR api_key_enc IS NOT NULL",
            name="api_key_required_for_keyed_models",
        ),
        CheckConstraint(
            "api_key_enc IS NULL OR length(api_key_enc) >= 20", name="api_key_enc_length"
        ),
        Index(
            "uq_model_configs_global_active",
            "model_type",
            unique=True,
            postgresql_where=text("scope = 'global' AND status = 'active'"),
        ),
        Index(
            "uq_model_configs_tenant_active",
            "tenant_id",
            "model_type",
            unique=True,
            postgresql_where=text("scope = 'tenant' AND status = 'active'"),
        ),
        UniqueConstraint(
            "scope",
            "tenant_id",
            "model_type",
            "version",
            name="uq_model_configs_scope_type_version",
            postgresql_nulls_not_distinct=True,
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True),
        nullable=False,
        server_default=text("gen_random_uuid()"),
    )
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    tenant_id: Mapped[UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="RESTRICT"),
        nullable=True,
    )
    model_type: Mapped[str] = mapped_column(String(16), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    base_url: Mapped[str] = mapped_column(Text, nullable=False)
    model_name: Mapped[str] = mapped_column(Text, nullable=False)
    api_key_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    api_key_mask: Mapped[str | None] = mapped_column(String(32), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    created_by: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("platform_users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)