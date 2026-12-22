"""M5-DEL-SAAS（TD-564）迁移往返与结构门禁（独立临时库）。

升级到 head → 核对平台复核列/约束/索引/权限补授 → downgrade 到父版本逐件退回 → 再升级可重放
→ `alembic check` 无漂移。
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
    temp_database_url,
    upgrade,
)

pytestmark = pytest.mark.integration

PARENT_REVISION = "d5f1a3c7e9b2"


def _dsn(temp_url: str) -> str:
    return temp_url.replace("postgresql+asyncpg://", "postgresql://")


async def _constraint_def(dsn: str, name: str) -> str:
    value = await scalar(
        dsn,
        "select pg_get_constraintdef(oid) from pg_constraint where conname = $1",
        name,
    )
    return str(value or "")


async def _index_def(dsn: str, name: str) -> str:
    rows = await fetch(
        dsn,
        "select indexdef from pg_indexes where schemaname = 'public' and indexname = $1",
        name,
    )
    assert len(rows) == 1, name
    return str(rows[0]["indexdef"])


def test_del_saas_migration_round_trip_and_schema_gate() -> None:
    admin_url = os.environ.get("TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("TEST_DATABASE_URL 未设置；先启动测试栈并导出 TEST_*")
    assert_test_database_dsn(admin_url)

    admin_dsn, temp_url, temp_database = temp_database_url(admin_url, "del_saas_roundtrip")
    asyncio.run(create_database(admin_dsn, temp_database))
    config = alembic_config(temp_url)
    dsn = _dsn(temp_url)
    try:
        upgrade(config)
        for column in (
            "saas_reviewed_by",
            "saas_reviewed_at",
            "saas_review_decision",
            "saas_review_reason",
            "saas_review_idempotency_key",
            "saas_review_hash",
        ):
            assert asyncio.run(column_exists(dsn, "account_termination_requests", column)), column

        for constraint in (
            "ck_account_termination_requests_status_valid",
            "ck_account_termination_requests_retention_fields_consistent",
            "ck_account_termination_requests_approver_origin_exclusive",
            "ck_account_termination_requests_saas_review_fields_consistent",
            "fk_account_termination_requests_saas_reviewed_by_platform_users",
            "ck_account_termination_events_event_actor_semantics",
            "ck_account_termination_events_event_type_valid",
        ):
            assert asyncio.run(constraint_exists(dsn, constraint)), constraint

        status_check = asyncio.run(
            _constraint_def(dsn, "ck_account_termination_requests_status_valid")
        )
        assert "PENDING_SAAS_REVIEW" in status_check
        retention_check = asyncio.run(
            _constraint_def(dsn, "ck_account_termination_requests_retention_fields_consistent")
        )
        assert "PENDING_SAAS_REVIEW" in retention_check
        assert "saas_reviewed_by" in retention_check and "approved_by" in retention_check
        saas_check = asyncio.run(
            _constraint_def(dsn, "ck_account_termination_requests_saas_review_fields_consistent")
        )
        for token in (
            "saas_reviewed_by",
            "saas_reviewed_at",
            "saas_review_decision",
            "saas_review_reason",
            "saas_review_idempotency_key",
            "saas_review_hash",
            "approve",
            "reject",
            ">= 8",
            "<= 128",
            "= 64",
        ):
            assert token in saas_check, token
        origin_check = asyncio.run(
            _constraint_def(dsn, "ck_account_termination_requests_approver_origin_exclusive")
        )
        assert "approved_by IS NULL" in origin_check
        assert "saas_reviewed_by IS NULL" in origin_check and " OR " in origin_check
        event_check = asyncio.run(
            _constraint_def(dsn, "ck_account_termination_events_event_type_valid")
        )
        assert "saas_approved" in event_check and "saas_rejected" in event_check
        actor_check = asyncio.run(
            _constraint_def(dsn, "ck_account_termination_events_event_actor_semantics")
        )
        assert "saas_approved" in actor_check and "saas_rejected" in actor_check
        assert "actor_id IS NULL" in actor_check

        active_index = asyncio.run(
            _index_def(dsn, "uq_account_termination_requests_tenant_subject_active")
        )
        assert "UNIQUE" in active_index and "PENDING_SAAS_REVIEW" in active_index
        queue_index = asyncio.run(_index_def(dsn, "ix_account_termination_requests_tenant_created"))
        assert "tenant_id" in queue_index and "created_at" in queue_index
        reviewer_index = asyncio.run(
            _index_def(dsn, "uq_account_termination_requests_saas_reviewer_key")
        )
        assert "UNIQUE" in reviewer_index
        assert "tenant_id" not in reviewer_index
        for token in (
            "saas_reviewed_by",
            "saas_review_idempotency_key",
            "WHERE",
        ):
            assert token in reviewer_index, token

        permission_grants = asyncio.run(
            fetch(
                dsn,
                "select pr.code from platform_roles pr "
                "join platform_role_permissions prp on prp.platform_role_id = pr.id "
                "join permissions p on p.id = prp.permission_id "
                "where p.code = $1 order by pr.code",
                "platform.account_termination.review",
            )
        )
        role_codes = [str(row["code"]) for row in permission_grants]
        assert "platform_super_admin" in role_codes
        assert "platform_operator" not in role_codes
        assert "platform_auditor" not in role_codes

        # 手工授给其它平台角色的存量授权：downgrade 也应清理干净，不因 FK 阻断。
        asyncio.run(
            scalar(
                dsn,
                "insert into public.platform_role_permissions (platform_role_id, permission_id) "
                "select pr.id, p.id from public.platform_roles pr "
                "join public.permissions p on p.code = $1 "
                "where pr.code = 'platform_operator' returning id",
                "platform.account_termination.review",
            )
        )

        downgrade(config, PARENT_REVISION)
        for column in (
            "saas_reviewed_by",
            "saas_reviewed_at",
            "saas_review_decision",
            "saas_review_reason",
            "saas_review_idempotency_key",
            "saas_review_hash",
        ):
            assert not asyncio.run(column_exists(dsn, "account_termination_requests", column)), (
                column
            )
        for constraint in (
            "ck_account_termination_requests_approver_origin_exclusive",
            "ck_account_termination_requests_saas_review_fields_consistent",
            "fk_account_termination_requests_saas_reviewed_by_platform_users",
        ):
            assert not asyncio.run(constraint_exists(dsn, constraint)), constraint
        assert "PENDING_SAAS_REVIEW" not in asyncio.run(
            _constraint_def(dsn, "ck_account_termination_requests_status_valid")
        )
        assert not asyncio.run(
            constraint_exists(dsn, "uq_account_termination_requests_saas_reviewer_key")
        )
        assert (
            asyncio.run(
                scalar(
                    dsn,
                    "select count(*) from permissions where code = $1",
                    "platform.account_termination.review",
                )
            )
            == 0
        )
        assert (
            asyncio.run(
                scalar(
                    dsn,
                    "select count(*) from platform_role_permissions prp "
                    "join permissions p on p.id = prp.permission_id where p.code = $1",
                    "platform.account_termination.review",
                )
            )
            == 0
        )
        assert "PENDING_SAAS_REVIEW" not in asyncio.run(
            _index_def(dsn, "uq_account_termination_requests_tenant_subject_active")
        )

        upgrade(config)
        assert asyncio.run(column_exists(dsn, "account_termination_requests", "saas_reviewed_by"))
        assert "PENDING_SAAS_REVIEW" in asyncio.run(
            _constraint_def(dsn, "ck_account_termination_requests_status_valid")
        )
        command.check(config)
    finally:
        asyncio.run(drop_database(admin_dsn, temp_database))


def test_del_saas_downgrade_blocked_with_platform_review_rows() -> None:
    admin_url = os.environ.get("TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("TEST_DATABASE_URL 未设置；先启动测试栈并导出 TEST_*")
    assert_test_database_dsn(admin_url)

    admin_dsn, temp_url, temp_database = temp_database_url(admin_url, "del_saas_block")
    asyncio.run(create_database(admin_dsn, temp_database))
    config = alembic_config(temp_url)
    dsn = _dsn(temp_url)
    try:
        upgrade(config)
        tenant_id = asyncio.run(
            scalar(
                dsn,
                "insert into public.tenants (school_code, name, status) "
                "values ($1, $2, 'active') returning id",
                "SAASMIG",
                "迁移阻断测试校",
            )
        )
        user_id = asyncio.run(
            scalar(
                dsn,
                "insert into public.users (tenant_id, user_type, login_id, display_name, "
                "password_hash, status, must_change_password, mfa_enabled) "
                "values ($1, 'teacher', $2, $3, 'x', 'active', false, false) returning id",
                tenant_id,
                "saas-mig-super",
                "迁移超管",
            )
        )
        asyncio.run(
            scalar(
                dsn,
                "insert into public.account_termination_requests "
                "(tenant_id, subject_user_id, requested_by, initiator_type, status) "
                "values ($1, $2, $2, 'SELF', 'PENDING_SAAS_REVIEW') returning id",
                tenant_id,
                user_id,
            )
        )
        with pytest.raises(Exception) as excinfo:
            downgrade(config, PARENT_REVISION)
        assert "cannot downgrade m5-del-saas" in str(excinfo.value)
        assert asyncio.run(
            column_exists(dsn, "account_termination_requests", "saas_reviewed_by")
        )
    finally:
        asyncio.run(drop_database(admin_dsn, temp_database))
