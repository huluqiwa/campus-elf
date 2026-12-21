"""M5-DEL-05 迁移往返与只读结构核对（独立临时库）。

升级到 head → 核对新表/列/约束/RLS/GRANT/部分索引 → downgrade 到 DEL-05 父版本逐件退回
→ 再升级可重放 → `alembic check` 无漂移。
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


def _dsn(temp_url: str) -> str:
    return temp_url.replace("postgresql+asyncpg://", "postgresql://")


async def _column_notnull(dsn: str, table: str, column: str) -> bool:
    value = await scalar(
        dsn,
        """
        select a.attnotnull
          from pg_attribute a
          join pg_class c on c.oid = a.attrelid
          join pg_namespace n on n.oid = c.relnamespace
         where n.nspname = 'public' and c.relname = $1
           and a.attname = $2 and a.attnum > 0 and not a.attisdropped
        """,
        table,
        column,
    )
    return bool(value)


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


async def _constraint_def(dsn: str, name: str) -> str:
    value = await scalar(
        dsn,
        "select pg_get_constraintdef(oid) from pg_constraint where conname = $1",
        name,
    )
    return str(value or "")


def test_del05_migration_round_trip_and_schema_gate() -> None:
    admin_url = os.environ.get("TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("TEST_DATABASE_URL 未设置；先启动测试栈并导出 TEST_*")
    assert_test_database_dsn(admin_url)

    admin_dsn, temp_url, temp_database = temp_database_url(admin_url, "del05_roundtrip")
    asyncio.run(create_database(admin_dsn, temp_database))
    config = alembic_config(temp_url)
    dsn = _dsn(temp_url)
    try:
        upgrade(config)
        assert asyncio.run(table_exists(dsn, "deletion_proofs"))
        assert asyncio.run(column_exists(dsn, "account_termination_requests", "proof_id"))
        assert asyncio.run(column_exists(dsn, "deletion_proofs", "evidence_object_key"))
        assert not asyncio.run(
            _column_notnull(dsn, "account_termination_events", "actor_id")
        )
        for constraint in (
            "pk_deletion_proofs",
            "uq_deletion_proofs_id_tenant_id",
            "uq_deletion_proofs_tenant_request",
            "fk_deletion_proofs_request_id",
            "ck_deletion_proofs_scope_hash_length",
            "ck_deletion_proofs_backup_expiry_after_generated",
            "uq_account_termination_requests_proof_id",
            "fk_account_termination_requests_proof_id",
            "ck_account_termination_requests_anonymized_proof_consistent",
            "ck_account_termination_events_event_actor_semantics",
        ):
            assert asyncio.run(constraint_exists(dsn, constraint)), constraint
        event_check = asyncio.run(_constraint_def(dsn, "ck_account_termination_events_event_type_valid"))
        assert "anonymized" in event_check
        actor_check = asyncio.run(
            _constraint_def(dsn, "ck_account_termination_events_event_actor_semantics")
        )
        assert "anonymized" in actor_check and "actor_id IS NULL" in actor_check

        enabled, forced, policies = asyncio.run(_rls_state(dsn, "deletion_proofs"))
        assert enabled and forced
        assert "deletion_proofs_tenant_isolation" in policies
        privileges = asyncio.run(_table_privileges(dsn, "campus_elf_tenant", "deletion_proofs"))
        assert privileges == {
            "SELECT": True,
            "INSERT": True,
            "UPDATE": False,
            "DELETE": False,
        }
        scope_hash_check = asyncio.run(
            _constraint_def(dsn, "ck_deletion_proofs_scope_hash_length")
        )
        assert "[0-9a-f]{64}" in scope_hash_check
        index_rows = asyncio.run(
            fetch(
                dsn,
                "select indexdef from pg_indexes "
                "where schemaname = 'public' "
                "and indexname = 'ix_account_termination_requests_due'",
            )
        )
        assert len(index_rows) == 1
        index_def = str(index_rows[0]["indexdef"])
        assert "retention_end_at" in index_def and "RETENTION_READONLY" in index_def

        # head 后续新增迁移后，"-1" 只会降最新一条；固定退到 DEL-05 的父版本，
        # 验证 DEL-05 本身的 downgrade 与后续迁移可整体重放。
        downgrade(config, "b8c0e2f4a6d8")
        assert not asyncio.run(table_exists(dsn, "deletion_proofs"))
        assert not asyncio.run(
            column_exists(dsn, "account_termination_requests", "proof_id")
        )
        assert asyncio.run(_column_notnull(dsn, "account_termination_events", "actor_id"))
        assert not asyncio.run(
            constraint_exists(dsn, "ck_account_termination_events_event_actor_semantics")
        )

        upgrade(config)
        assert asyncio.run(table_exists(dsn, "deletion_proofs"))
        assert not asyncio.run(
            _column_notnull(dsn, "account_termination_events", "actor_id")
        )
        command.check(config)
    finally:
        asyncio.run(drop_database(admin_dsn, temp_database))