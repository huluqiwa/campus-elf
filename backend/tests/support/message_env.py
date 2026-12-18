"""消息中心集成/业务场景测试共享环境：两所学校 + 平台运营 + 多角色账号。"""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth import revocation
from app.config import get_settings
from app.db.session import dispose_engine
from app.main import create_app
from tests.support.auth import (
    TEST_PLATFORM_PASSWORD,
    login_platform,
    login_tenant,
    seed_platform_user,
    seed_tenant_user,
)
from tests.support.db import clean_test_data, database_url, make_test_engine

SCHOOL_A = "SCH-MSG-A"
SCHOOL_B = "SCH-MSG-B"
PASSWORD = "Message-Test-Pass-1"

ADMIN_A = "msg-admin-a"
TEACHER_A = "msg-teacher-a"
TEACHER_NOMAIL = "msg-teacher-nomail"
STUDENT_A = "msg-student-a"
STUDENT_A2 = "msg-student-a2"
NO_PERM_A = "msg-noperm-a"
ADMIN_B = "msg-admin-b"
STUDENT_B = "msg-student-b"
PLATFORM_OPERATOR = "msg-platform-operator"
PLATFORM_OTHER = "msg-platform-other"

ADMIN_A_EMAIL = "admin-a@example.test"
TEACHER_A_EMAIL = "teacher-a@example.test"
STUDENT_A_EMAIL = "student-a@example.test"
STUDENT_A2_EMAIL = "student-a2@example.test"
ADMIN_B_EMAIL = "admin-b@example.test"
STUDENT_B_EMAIL = "student-b@example.test"

SCHOOL_PERMS = ("school.message.view", "school.message.send", "school.message.read")
CAMPUS_PERMS = ("campus.message.view", "campus.message.send")


@dataclass(frozen=True)
class MessageEnv:
    tenant_a: UUID
    tenant_b: UUID
    admin_a_id: UUID
    teacher_a_id: UUID
    teacher_nomail_id: UUID
    student_a_id: UUID
    student_a2_id: UUID
    no_perm_a_id: UUID
    admin_b_id: UUID
    student_b_id: UUID
    platform_id: UUID
    platform_other_id: UUID


async def _seed_data(engine: AsyncEngine) -> MessageEnv:
    tenant_a, admin_a_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_A,
        login_id=ADMIN_A,
        password=PASSWORD,
        user_type="school_admin",
        email=ADMIN_A_EMAIL,
        permissions=SCHOOL_PERMS,
    )
    _, teacher_a_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_A,
        login_id=TEACHER_A,
        password=PASSWORD,
        user_type="teacher",
        email=TEACHER_A_EMAIL,
        permissions=SCHOOL_PERMS + CAMPUS_PERMS,
    )
    _, teacher_nomail_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_A,
        login_id=TEACHER_NOMAIL,
        password=PASSWORD,
        user_type="teacher",
        email=None,
        permissions=SCHOOL_PERMS,
    )
    _, student_a_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_A,
        login_id=STUDENT_A,
        password=PASSWORD,
        user_type="student",
        email=STUDENT_A_EMAIL,
        permissions=CAMPUS_PERMS,
        scope_types=("self",),
    )
    _, student_a2_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_A,
        login_id=STUDENT_A2,
        password=PASSWORD,
        user_type="student",
        email=STUDENT_A2_EMAIL,
        permissions=CAMPUS_PERMS,
        scope_types=("self",),
    )
    _, no_perm_a_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_A,
        login_id=NO_PERM_A,
        password=PASSWORD,
        user_type="teacher",
        email="noperm-a@example.test",
        permissions=(),
    )
    tenant_b, admin_b_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_B,
        login_id=ADMIN_B,
        password=PASSWORD,
        user_type="school_admin",
        email=ADMIN_B_EMAIL,
        permissions=SCHOOL_PERMS,
    )
    _, student_b_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_B,
        login_id=STUDENT_B,
        password=PASSWORD,
        user_type="student",
        email=STUDENT_B_EMAIL,
        permissions=CAMPUS_PERMS,
        scope_types=("self",),
    )
    await seed_platform_user(
        engine,
        account=PLATFORM_OPERATOR,
        permissions=("platform.message.send", "platform.message.view"),
        email="platform-operator@example.test",
    )
    platform_id = await _scalar(
        engine, "select id from platform_users where account = :account", account=PLATFORM_OPERATOR
    )
    await seed_platform_user(
        engine,
        account=PLATFORM_OTHER,
        permissions=("platform.message.send", "platform.message.view"),
        email="platform-other@example.test",
    )
    platform_other_id = await _scalar(
        engine, "select id from platform_users where account = :account", account=PLATFORM_OTHER
    )
    return MessageEnv(
        tenant_a=tenant_a,
        tenant_b=tenant_b,
        admin_a_id=admin_a_id,
        teacher_a_id=teacher_a_id,
        teacher_nomail_id=teacher_nomail_id,
        student_a_id=student_a_id,
        student_a2_id=student_a2_id,
        no_perm_a_id=no_perm_a_id,
        admin_b_id=admin_b_id,
        student_b_id=student_b_id,
        platform_id=UUID(str(platform_id)),
        platform_other_id=UUID(str(platform_other_id)),
    )


async def _scalar(engine: AsyncEngine, sql: str, **params: Any) -> Any:
    async with engine.connect() as conn:
        return await conn.scalar(text(sql), params)


@asynccontextmanager
async def message_env(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[MessageEnv]:
    """清空测试库、种两所学校与平台账号，并指向真实测试服务栈。"""

    admin_engine = make_test_engine("admin")
    try:
        await clean_test_data(admin_engine)
        env = await _seed_data(admin_engine)
    finally:
        await admin_engine.dispose()

    monkeypatch.setenv("DATABASE_URL", database_url("tenant"))
    monkeypatch.setenv("PLATFORM_DATABASE_URL", database_url("platform"))
    monkeypatch.setenv("REDIS_URL", os.environ["TEST_REDIS_URL"])
    monkeypatch.setenv("REDIS_PREFIX", f"message-test-{uuid4().hex[:8]}")
    monkeypatch.setenv("DEV_SKIP_FILE_SCAN", "false")
    get_settings.cache_clear()
    await revocation.reset_client()
    try:
        yield env
    finally:
        await revocation.reset_client()
        await dispose_engine()
        get_settings.cache_clear()


def make_client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test")


async def login(client: AsyncClient, login_id: str, school_code: str = SCHOOL_A) -> dict[str, str]:
    return await login_tenant(
        client, school_code=school_code, login_id=login_id, password=PASSWORD
    )


async def login_platform_operator(
    client: AsyncClient, account: str = PLATFORM_OPERATOR
) -> dict[str, str]:
    return await login_platform(client, account, password=TEST_PLATFORM_PASSWORD)


async def rows(sql: str, **params: Any) -> list[Any]:
    engine = make_test_engine("admin")
    try:
        async with engine.connect() as conn:
            return list((await conn.execute(text(sql), params)).mappings().all())
    finally:
        await engine.dispose()