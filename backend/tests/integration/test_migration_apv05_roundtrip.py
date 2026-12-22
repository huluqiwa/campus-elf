"""M5-APV-05 迁移往返与只读结构核对（独立临时库）。

升级到 head → 核对新表/列/约束/RLS/GRANT/索引/权限 → downgrade 到显式父 revision
`c4e6a8b0d2f1`（DEL-05，避免后续新增迁移后 `-1` 指向偏移）→ 再升级可重放 →
`alembic check` 无漂移。
"""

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

# M5-APV-05 的父 revision（M5-DEL-05）；显式目标避免后续追加迁移后 `-1` 相对 head 偏移。
APV05_PARENT_REVISION = "c4e6a8b0d2f1"


def _dsn(temp_url: str) -> str:
    return temp_url.replace("postgresql+asyncpg://", "postgresql://")


async def _table_privileges(dsn: str, role: str, table: str) -> dict[str, bool]:
    rows = await fetch(
        dsn,
        """
        select p as privilege,
               has_table_privilege($1, 'public.' || $2, p) as allowed
          from unnest(array['SELECT', 'INSERT', 'UPDATE', 'DELETE']) as p
        """,
        role,
        table,
    )
    return {str(row["privilege"]): bool(row["allowed"]) for row in rows}


async def _rls_state(dsn: str, table: str) -> tuple[bool, bool, list[str]]:
    rows = await fetch(
        dsn,
        """
        select c.relrowsecurity, c.relforcerowsecurity,
               (select array_agg(p.policyname order by p.policyname)
                  from pg_policies p
                 where p.schemaname = 'public' and p.tablename = c.relname) as policies
          from pg_class c
          join pg_namespace n on n.oid = c.relnamespace
         where n.nspname = 'public' and c.relname = $1
        """,
        table,
    )
    row = rows[0]
    policies = [str(item) for item in (row["policies"] or [])]
    return bool(row["relrowsecurity"]), bool(row["relforcerowsecurity"]), policies


async def _column_default(dsn: str, table: str, column: str) -> str:
    value = await scalar(
        dsn,
        """
        select column_default
          from information_schema.columns
         where table_schema = 'public' and table_name = $1 and column_name = $2
        """,
        table,
        column,
    )
    return str(value or "")


async def _constraint_def(dsn: str, name: str) -> str:
    value = await scalar(
        dsn,
        "select pg_get_constraintdef(oid) from pg_constraint where conname = $1",
        name,
    )
    return str(value or "")


async def _constraint_delete_action(dsn: str, name: str) -> str:
    value = await scalar(
        dsn,
        "select confdeltype::text from pg_constraint where conname = $1",
        name,
    )
    return str(value or "")


async def _permission_exists(dsn: str, code: str) -> bool:
    value = await scalar(
        dsn, "select count(*) from permissions where code = $1", code
    )
    return int(value or 0) == 1


def test_apv05_migration_round_trip_and_schema_gate() -> None:
    admin_url = os.environ.get("TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("TEST_DATABASE_URL 未设置；先启动测试栈并导出 TEST_*")
    assert_test_database_dsn(admin_url)

    admin_dsn, temp_url, temp_database = temp_database_url(admin_url, "apv05_roundtrip")
    asyncio.run(create_database(admin_dsn, temp_database))
    config = alembic_config(temp_url)
    dsn = _dsn(temp_url)
    try:
        upgrade(config)
        assert asyncio.run(table_exists(dsn, "approval_cc_recipients"))
        assert asyncio.run(column_exists(dsn, "approval_types", "remind_after_hours"))
        assert asyncio.run(column_exists(dsn, "approval_types", "escalate_after_hours"))
        assert asyncio.run(column_exists(dsn, "approval_steps", "reminded_at"))
        assert asyncio.run(column_exists(dsn, "approval_steps", "escalated_at"))
        for constraint in (
            "pk_approval_cc_recipients",
            "uq_approval_cc_recipients_id_tenant_id",
            "uq_approval_cc_recipients_tenant_request_user",
            "fk_approval_cc_recipients_tenant_id_tenants",
            "fk_approval_cc_recipients_request_id_approval_requests",
            "fk_approval_cc_recipients_user_id_users",
            "fk_approval_cc_recipients_added_by_users",
            "ck_approval_types_remind_hours_range",
            "ck_approval_types_escalate_hours_range",
            "ck_approval_types_timeout_hours_ordered",
            "ck_approval_steps_timeout_markers_ordered",
        ):
            assert asyncio.run(constraint_exists(dsn, constraint)), constraint

        assert asyncio.run(
            _constraint_delete_action(
                dsn, "fk_approval_cc_recipients_request_id_approval_requests"
            )
        ) == "c"
        assert asyncio.run(
            _constraint_delete_action(dsn, "fk_approval_cc_recipients_user_id_users")
        ) == "r"
        assert asyncio.run(
            _constraint_delete_action(dsn, "fk_approval_cc_recipients_added_by_users")
        ) == "r"

        assert "24" in asyncio.run(_column_default(dsn, "approval_types", "remind_after_hours"))
        assert "48" in asyncio.run(_column_default(dsn, "approval_types", "escalate_after_hours"))
        assert "1" in asyncio.run(_constraint_def(dsn, "ck_approval_types_remind_hours_range"))
        assert "720" in asyncio.run(_constraint_def(dsn, "ck_approval_types_remind_hours_range"))
        assert "escalate_after_hours > remind_after_hours" in asyncio.run(
            _constraint_def(dsn, "ck_approval_types_timeout_hours_ordered")
        )
        markers = asyncio.run(
            _constraint_def(dsn, "ck_approval_steps_timeout_markers_ordered")
        )
        assert "escalated_at IS NULL" in markers and "reminded_at IS NOT NULL" in markers

        enabled, forced, policies = asyncio.run(_rls_state(dsn, "approval_cc_recipients"))
        assert enabled and forced
        assert "approval_cc_recipients_tenant_isolation" in policies
        privileges = asyncio.run(
            _table_privileges(dsn, "campus_elf_tenant", "approval_cc_recipients")
        )
        assert privileges == {
            "SELECT": True,
            "INSERT": True,
            "UPDATE": False,
            "DELETE": True,
        }
        index_names = {
            str(row["indexname"])
            for row in asyncio.run(
                fetch(
                    dsn,
                    "select indexname from pg_indexes "
                    "where schemaname = 'public' and tablename = 'approval_cc_recipients'",
                )
            )
        }
        assert {
            "ix_approval_cc_recipients_tenant_id",
            "ix_approval_cc_recipients_tenant_request",
            "ix_approval_cc_recipients_tenant_user",
        } <= index_names
        assert asyncio.run(_permission_exists(dsn, "school.approval.config"))

        downgrade(config, APV05_PARENT_REVISION)
        assert not asyncio.run(table_exists(dsn, "approval_cc_recipients"))
        assert not asyncio.run(column_exists(dsn, "approval_types", "remind_after_hours"))
        assert not asyncio.run(column_exists(dsn, "approval_types", "escalate_after_hours"))
        assert not asyncio.run(column_exists(dsn, "approval_steps", "reminded_at"))
        assert not asyncio.run(column_exists(dsn, "approval_steps", "escalated_at"))
        assert not asyncio.run(_permission_exists(dsn, "school.approval.config"))
        for constraint in (
            "ck_approval_types_remind_hours_range",
            "ck_approval_types_escalate_hours_range",
            "ck_approval_types_timeout_hours_ordered",
            "ck_approval_steps_timeout_markers_ordered",
        ):
            assert not asyncio.run(constraint_exists(dsn, constraint)), constraint

        upgrade(config)
        assert asyncio.run(table_exists(dsn, "approval_cc_recipients"))
        assert asyncio.run(column_exists(dsn, "approval_types", "remind_after_hours"))
        assert asyncio.run(column_exists(dsn, "approval_steps", "escalated_at"))
        assert asyncio.run(_permission_exists(dsn, "school.approval.config"))
        command.check(config)
    finally:
        asyncio.run(drop_database(admin_dsn, temp_database))