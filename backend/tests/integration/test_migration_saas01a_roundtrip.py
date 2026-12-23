"""M6-SAAS-01A 迁移往返、结构、RLS 与授权门禁（独立临时库）。"""

from __future__ import annotations

import asyncio
import os

import pytest
from alembic import command

from tests.support.dsn import assert_test_database_dsn
from tests.support.migrations import (
    alembic_config,
    column_exists,
    constraint_exists,
    create_database,
    downgrade,
    drop_database,
    fetch,
    scalar,
    table_exists,
    temp_database_url,
    upgrade,
)

pytestmark = pytest.mark.integration

PARENT_REVISION = "e7b2c4d6f8a0"


def _dsn(temp_url: str) -> str:
    return temp_url.replace("postgresql+asyncpg://", "postgresql://")


async def _index_def(dsn: str, name: str) -> str:
    rows = await fetch(
        dsn,
        "select indexdef from pg_indexes where schemaname = 'public' and indexname = $1",
        name,
    )
    assert len(rows) == 1, name
    return str(rows[0]["indexdef"])


def test_saas01a_model_configs_migration_round_trip_and_schema_gate() -> None:
    admin_url = os.environ.get("TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("TEST_DATABASE_URL 未设置；先启动测试栈并导出 TEST_*")
    assert_test_database_dsn(admin_url)

    admin_dsn, temp_url, temp_database = temp_database_url(admin_url, "saas01a_roundtrip")
    asyncio.run(create_database(admin_dsn, temp_database))
    config = alembic_config(temp_url)
    dsn = _dsn(temp_url)
    try:
        upgrade(config)
        assert asyncio.run(table_exists(dsn, "model_configs"))

        for column in (
            "id",
            "scope",
            "tenant_id",
            "model_type",
            "provider",
            "base_url",
            "model_name",
            "api_key_enc",
            "api_key_mask",
            "version",
            "status",
            "created_by",
            "created_at",
            "reason",
        ):
            assert asyncio.run(column_exists(dsn, "model_configs", column)), column

        for constraint in (
            "pk_model_configs",
            "fk_model_configs_tenant_id_tenants",
            "fk_model_configs_created_by_platform_users",
            "uq_model_configs_scope_type_version",
            "ck_model_configs_scope_valid",
            "ck_model_configs_scope_tenant_consistent",
            "ck_model_configs_model_type_valid",
            "ck_model_configs_provider_valid",
            "ck_model_configs_model_type_provider_consistent",
            "ck_model_configs_status_valid",
            "ck_model_configs_version_positive",
            "ck_model_configs_reason_required",
            "ck_model_configs_base_url_required",
            "ck_model_configs_model_name_required",
            "ck_model_configs_api_key_fields_consistent",
            "ck_model_configs_api_key_required_for_keyed_models",
            "ck_model_configs_api_key_enc_length",
        ):
            assert asyncio.run(constraint_exists(dsn, constraint)), constraint

        global_active = asyncio.run(_index_def(dsn, "uq_model_configs_global_active"))
        assert "UNIQUE" in global_active and "model_type" in global_active
        assert "scope" in global_active and "'global'" in global_active
        assert "'active'" in global_active and "WHERE" in global_active
        tenant_active = asyncio.run(_index_def(dsn, "uq_model_configs_tenant_active"))
        assert "UNIQUE" in tenant_active
        assert "tenant_id" in tenant_active and "model_type" in tenant_active
        assert "'tenant'" in tenant_active and "'active'" in tenant_active
        version_unique = asyncio.run(
            _index_def(dsn, "uq_model_configs_scope_type_version")
        )
        assert "UNIQUE" in version_unique and "NULLS NOT DISTINCT" in version_unique
        assert "scope" in version_unique and "tenant_id" in version_unique
        assert "model_type" in version_unique and "version" in version_unique

        rls = asyncio.run(
            fetch(
                dsn,
                "select relrowsecurity, relforcerowsecurity from pg_class "
                "where oid = 'public.model_configs'::regclass",
            )
        )
        assert len(rls) == 1
        assert bool(rls[0]["relrowsecurity"]) is True
        assert bool(rls[0]["relforcerowsecurity"]) is True

        policies = asyncio.run(
            fetch(
                dsn,
                "select policyname, roles, cmd, qual, with_check from pg_policies "
                "where schemaname = 'public' and tablename = 'model_configs' "
                "order by policyname",
            )
        )
        by_name = {str(row["policyname"]): row for row in policies}
        assert set(by_name) == {"platform_scope", "tenant_read"}
        assert "platform_context" in str(by_name["platform_scope"]["qual"])
        assert "platform_context" in str(by_name["platform_scope"]["with_check"])
        assert "campus_elf_platform" in str(by_name["platform_scope"]["roles"])
        tenant_policy = by_name["tenant_read"]
        assert "campus_elf_tenant" in str(tenant_policy["roles"])
        assert str(tenant_policy["cmd"]).upper() == "SELECT"
        assert "app.tenant_id" in str(tenant_policy["qual"])
        assert "'global'" in str(tenant_policy["qual"])
        assert "tenant_id IS NULL" in str(tenant_policy["qual"])
        assert tenant_policy["with_check"] is None

        privileges = asyncio.run(
            fetch(
                dsn,
                "select "
                "has_table_privilege('campus_elf_tenant', 'public.model_configs', 'SELECT') as t_sel, "
                "has_table_privilege('campus_elf_tenant', 'public.model_configs', 'INSERT') as t_ins, "
                "has_table_privilege('campus_elf_tenant', 'public.model_configs', 'UPDATE') as t_upd, "
                "has_table_privilege('campus_elf_tenant', 'public.model_configs', 'DELETE') as t_del, "
                "has_table_privilege('campus_elf_platform', 'public.model_configs', 'SELECT') as p_sel, "
                "has_table_privilege('campus_elf_platform', 'public.model_configs', 'INSERT') as p_ins, "
                "has_table_privilege('campus_elf_platform', 'public.model_configs', 'UPDATE') as p_upd, "
                "has_table_privilege('campus_elf_platform', 'public.model_configs', 'DELETE') as p_del",
            )
        )
        row = privileges[0]
        assert bool(row["t_sel"]) is True
        assert bool(row["t_ins"]) is False
        assert bool(row["t_upd"]) is False
        assert bool(row["t_del"]) is False
        assert bool(row["p_sel"]) is True
        assert bool(row["p_ins"]) is True
        assert bool(row["p_upd"]) is True
        # 平台连接不能删除配置版本/历史密文
        assert bool(row["p_del"]) is False

        downgrade(config, PARENT_REVISION)
        assert not asyncio.run(table_exists(dsn, "model_configs"))
        assert (
            asyncio.run(
                scalar(
                    dsn,
                    "select count(*) from pg_policies where tablename = 'model_configs'",
                )
            )
            == 0
        )

        upgrade(config)
        assert asyncio.run(table_exists(dsn, "model_configs"))
        assert asyncio.run(constraint_exists(dsn, "ck_model_configs_status_valid"))
        command.check(config)
    finally:
        asyncio.run(drop_database(admin_dsn, temp_database))