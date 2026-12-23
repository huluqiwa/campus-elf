"""M6-SAAS-01A 平台模型配置与密钥版本表。

- 新建 `model_configs`：版本化配置行（新增版本，不覆盖历史密钥），记录全局/租户模型配置与信封密文/掩码；
- CHECK 约束保证 scope/tenant、模型类型/provider、状态、版本与密钥字段一致性；
- 部分唯一索引保证每个作用域 + 模型类型最多一条 `active`；
- RLS：平台角色需 `app.platform_context='on'` 可读写（仅 SELECT/INSERT/UPDATE，不授
  DELETE，版本历史不可抹除）；租户角色仅 SELECT 全局行与本校租户行（不能写），
  用于运行时按租户连接解析生效配置。

downgrade 直接删除表（配置数据与审计记录无要求保留到旧版本；旧版本代码不读该表）。
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision: str = "f1a3c5e7b9d1"
down_revision: str | None = "e7b2c4d6f8a0"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "model_configs",
        sa.Column(
            "id",
            pg.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("scope", sa.String(length=16), nullable=False),
        sa.Column("tenant_id", pg.UUID(as_uuid=True), nullable=True),
        sa.Column("model_type", sa.String(length=16), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("base_url", sa.Text(), nullable=False),
        sa.Column("model_name", sa.Text(), nullable=False),
        sa.Column("api_key_enc", sa.Text(), nullable=True),
        sa.Column("api_key_mask", sa.String(length=32), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_by", pg.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_model_configs_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["platform_users.id"],
            name="fk_model_configs_created_by_platform_users",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_model_configs"),
        sa.CheckConstraint(
            "scope IN ('global', 'tenant')",
            name="scope_valid",
        ),
        sa.CheckConstraint(
            "(scope = 'global' AND tenant_id IS NULL)"
            " OR (scope = 'tenant' AND tenant_id IS NOT NULL)",
            name="scope_tenant_consistent",
        ),
        sa.CheckConstraint(
            "model_type IN ('llm', 'embedding', 'rerank', 'vlm')",
            name="model_type_valid",
        ),
        sa.CheckConstraint(
            "provider IN ('openai_compat', 'tei')",
            name="provider_valid",
        ),
        sa.CheckConstraint(
            "(model_type IN ('llm', 'vlm') AND provider = 'openai_compat')"
            " OR (model_type IN ('embedding', 'rerank') AND provider = 'tei')",
            name="model_type_provider_consistent",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'superseded', 'revoked')",
            name="status_valid",
        ),
        sa.CheckConstraint("version >= 1", name="version_positive"),
        sa.CheckConstraint(
            "reason IS NOT NULL AND length(btrim(reason)) > 0",
            name="reason_required",
        ),
        sa.CheckConstraint(
            "length(btrim(base_url)) > 0", name="base_url_required"
        ),
        sa.CheckConstraint(
            "length(btrim(model_name)) > 0", name="model_name_required"
        ),
        sa.CheckConstraint(
            "(api_key_enc IS NULL AND api_key_mask IS NULL)"
            " OR (api_key_enc IS NOT NULL AND api_key_mask IS NOT NULL)",
            name="api_key_fields_consistent",
        ),
        sa.CheckConstraint(
            "model_type IN ('embedding', 'rerank') OR api_key_enc IS NOT NULL",
            name="api_key_required_for_keyed_models",
        ),
        sa.CheckConstraint(
            "api_key_enc IS NULL OR length(api_key_enc) >= 20",
            name="api_key_enc_length",
        ),
    )
    op.create_index(
        "uq_model_configs_global_active",
        "model_configs",
        ["model_type"],
        unique=True,
        postgresql_where=sa.text("scope = 'global' AND status = 'active'"),
    )
    op.create_index(
        "uq_model_configs_tenant_active",
        "model_configs",
        ["tenant_id", "model_type"],
        unique=True,
        postgresql_where=sa.text("scope = 'tenant' AND status = 'active'"),
    )
    op.create_index(
        "ix_model_configs_scope_type_version",
        "model_configs",
        ["scope", "tenant_id", "model_type", "version"],
    )

    op.execute("ALTER TABLE model_configs ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE model_configs FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY platform_scope ON model_configs TO campus_elf_platform
        USING (current_setting('app.platform_context', true) = 'on')
        WITH CHECK (current_setting('app.platform_context', true) = 'on')
        """
    )
    tenant_expr = (
        "tenant_id = case when pg_input_is_valid("
        "current_setting('app.tenant_id', true), 'uuid') "
        "then current_setting('app.tenant_id', true)::uuid else null end"
    )
    op.execute(
        f"""
        CREATE POLICY tenant_read ON model_configs
        FOR SELECT TO campus_elf_tenant
        USING (
            (scope = 'global' AND tenant_id IS NULL)
            OR (scope = 'tenant' AND {tenant_expr})
        )
        """
    )
    op.execute("GRANT SELECT ON model_configs TO campus_elf_tenant")
    # 平台只可读/追加/改状态，不授 DELETE：版本历史与密文不可被平台连接抹除。
    op.execute("GRANT SELECT, INSERT, UPDATE ON model_configs TO campus_elf_platform")


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS tenant_read ON model_configs")
    op.execute("DROP POLICY IF EXISTS platform_scope ON model_configs")
    op.drop_index("ix_model_configs_scope_type_version", table_name="model_configs")
    op.drop_index("uq_model_configs_tenant_active", table_name="model_configs")
    op.drop_index("uq_model_configs_global_active", table_name="model_configs")
    op.drop_table("model_configs")
