"""请假集成/业务场景测试共享环境：两所学校、学生/班级/审批人账号。"""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.auth import revocation
from app.config import get_settings
from app.db.session import dispose_engine
from app.main import create_app
from tests.support.auth import login_tenant, seed_platform_user, seed_tenant_user
from tests.support.db import clean_test_data, database_url, make_test_engine

SCHOOL_A = "SCH-LEAVE-A"
SCHOOL_B = "SCH-LEAVE-B"
PASSWORD = "Leave-Test-Pass-1"

STUDENT = "leave-student"
STUDENT_OTHER = "leave-student-other"
STUDENT_NOPERM = "leave-student-noperm"
STUDENT_UNASSIGNED = "leave-student-unassigned"
STUDENT_NOPROFILE = "leave-student-noprofile"
STUDENT_CLASS2 = "leave-student-class2"
HEAD_TEACHER = "leave-head-teacher"
COUNSELOR = "leave-counselor"
OTHER_TEACHER = "leave-other-teacher"
NO_PERM_APPROVER = "leave-approver-noperm"
KB_UPLOADER = "leave-kb-uploader"
PLATFORM_OPERATOR = "leave-platform-operator"
B_STUDENT = "leave-b-student"
B_TEACHER = "leave-b-teacher"


@dataclass(frozen=True)
class LeaveEnv:
    tenant_a: UUID
    tenant_b: UUID
    student_id: UUID
    student_other_id: UUID
    student_noperm_id: UUID
    student_unassigned_id: UUID
    student_noprofile_id: UUID
    student_class2_id: UUID
    head_teacher_id: UUID
    counselor_id: UUID
    other_teacher_id: UUID
    no_perm_approver_id: UUID
    kb_uploader_id: UUID
    b_student_id: UUID
    b_teacher_id: UUID
    class_a1_id: UUID
    class_a2_id: UUID
    class_b_id: UUID


async def _seed_data(engine: AsyncEngine) -> LeaveEnv:
    student_perms = ("campus.leave.create", "campus.leave.withdraw")
    tenant_a, student_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_A,
        login_id=STUDENT,
        password=PASSWORD,
        user_type="student",
        permissions=student_perms,
        scope_types=("self",),
    )
    _, student_other_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_A,
        login_id=STUDENT_OTHER,
        password=PASSWORD,
        user_type="student",
        permissions=student_perms,
        scope_types=("self",),
    )
    _, student_noperm_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_A,
        login_id=STUDENT_NOPERM,
        password=PASSWORD,
        user_type="student",
        permissions=(),
        scope_types=("self",),
    )
    _, student_unassigned_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_A,
        login_id=STUDENT_UNASSIGNED,
        password=PASSWORD,
        user_type="student",
        permissions=student_perms,
        scope_types=("self",),
    )
    _, student_noprofile_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_A,
        login_id=STUDENT_NOPROFILE,
        password=PASSWORD,
        user_type="student",
        permissions=student_perms,
        scope_types=("self",),
    )
    _, student_class2_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_A,
        login_id=STUDENT_CLASS2,
        password=PASSWORD,
        user_type="student",
        permissions=student_perms,
        scope_types=("self",),
    )
    _, head_teacher_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_A,
        login_id=HEAD_TEACHER,
        password=PASSWORD,
        user_type="teacher",
        permissions=("school.approval.todo", "school.approval.leave"),
        scope_types=("school",),
    )
    _, counselor_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_A,
        login_id=COUNSELOR,
        password=PASSWORD,
        user_type="teacher",
        permissions=("school.approval.todo", "school.approval.leave"),
        scope_types=("school",),
    )
    _, other_teacher_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_A,
        login_id=OTHER_TEACHER,
        password=PASSWORD,
        user_type="teacher",
        permissions=("school.approval.todo", "school.approval.leave"),
        scope_types=("school",),
    )
    _, no_perm_approver_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_A,
        login_id=NO_PERM_APPROVER,
        password=PASSWORD,
        user_type="teacher",
        permissions=("school.approval.todo",),
        scope_types=("school",),
    )
    _, kb_uploader_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_A,
        login_id=KB_UPLOADER,
        password=PASSWORD,
        permissions=("school.kb.upload",),
        scope_types=("school",),
    )
    await seed_platform_user(
        engine,
        account=PLATFORM_OPERATOR,
        password=PASSWORD,
        permissions=(),
    )
    tenant_b, b_student_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_B,
        login_id=B_STUDENT,
        password=PASSWORD,
        user_type="student",
        permissions=student_perms,
        scope_types=("self",),
    )
    _, b_teacher_id = await seed_tenant_user(
        engine,
        school_code=SCHOOL_B,
        login_id=B_TEACHER,
        password=PASSWORD,
        user_type="teacher",
        permissions=("school.approval.todo", "school.approval.leave"),
        scope_types=("school",),
    )

    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        class_a1_id = await session.scalar(
            text(
                "insert into classes (tenant_id, entry_year, grade, name, status, "
                "head_teacher_id, counselor_id) values (:tid, 2026, '高一', '高一(1)班', "
                "'active', :head, :counselor) returning id"
            ),
            {"tid": tenant_a, "head": head_teacher_id, "counselor": counselor_id},
        )
        class_a2_id = await session.scalar(
            text(
                "insert into classes (tenant_id, entry_year, grade, name, status, "
                "head_teacher_id, counselor_id) values (:tid, 2026, '高一', '高一(2)班', "
                "'active', :head, null) returning id"
            ),
            {"tid": tenant_a, "head": no_perm_approver_id},
        )
        class_b_id = await session.scalar(
            text(
                "insert into classes (tenant_id, entry_year, grade, name, status, "
                "head_teacher_id, counselor_id) values (:tid, 2026, '高一', '高一(1)班', "
                "'active', :head, null) returning id"
            ),
            {"tid": tenant_b, "head": b_teacher_id},
        )
        student_rows = [
            (tenant_a, student_id, "S2026001", "张三", class_a1_id),
            (tenant_a, student_other_id, "S2026002", "李四", class_a1_id),
            (tenant_a, student_noperm_id, "S2026003", "无权限学生", class_a1_id),
            (tenant_a, student_unassigned_id, "S2026004", "未分班学生", None),
            (tenant_a, student_class2_id, "S2026005", "二班学生", class_a2_id),
            (tenant_b, b_student_id, "B2026001", "跨租学生", class_b_id),
        ]
        for tid, uid, student_no, name, class_id in student_rows:
            await session.execute(
                text(
                    "insert into students (tenant_id, user_id, student_no, name, class_id) "
                    "values (:tid, :uid, :no, :name, :cid)"
                ),
                {"tid": tid, "uid": uid, "no": student_no, "name": name, "cid": class_id},
            )
        assert class_a1_id is not None and class_a2_id is not None and class_b_id is not None
        return LeaveEnv(
            tenant_a=tenant_a,
            tenant_b=tenant_b,
            student_id=student_id,
            student_other_id=student_other_id,
            student_noperm_id=student_noperm_id,
            student_unassigned_id=student_unassigned_id,
            student_noprofile_id=student_noprofile_id,
            student_class2_id=student_class2_id,
            head_teacher_id=head_teacher_id,
            counselor_id=counselor_id,
            other_teacher_id=other_teacher_id,
            no_perm_approver_id=no_perm_approver_id,
            kb_uploader_id=kb_uploader_id,
            b_student_id=b_student_id,
            b_teacher_id=b_teacher_id,
            class_a1_id=class_a1_id,
            class_a2_id=class_a2_id,
            class_b_id=class_b_id,
        )


@asynccontextmanager
async def leave_env(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[LeaveEnv]:
    """清空测试库、种学校/班级/学生/审批人账号并指向测试服务栈。"""

    admin_engine = make_test_engine("admin")
    try:
        await clean_test_data(admin_engine)
        env = await _seed_data(admin_engine)
    finally:
        await admin_engine.dispose()

    monkeypatch.setenv("DATABASE_URL", database_url("tenant"))
    monkeypatch.setenv("PLATFORM_DATABASE_URL", database_url("platform"))
    monkeypatch.setenv("REDIS_URL", os.environ["TEST_REDIS_URL"])
    monkeypatch.setenv("REDIS_PREFIX", f"leave-test-{uuid4().hex[:8]}")
    # 测试环境不触发文件扫描/对象存储；保持生产禁用开关语义显式为 false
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
    """构造指向 ASGI 应用的测试客户端。"""

    return AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test")


async def login(
    client: AsyncClient, login_id: str, school_code: str = SCHOOL_A
) -> dict[str, str]:
    return await login_tenant(
        client, school_code=school_code, login_id=login_id, password=PASSWORD
    )


async def rows(sql: str, **params: Any) -> list[Any]:
    engine = make_test_engine("admin")
    try:
        async with engine.connect() as conn:
            return list((await conn.execute(text(sql), params)).mappings().all())
    finally:
        await engine.dispose()


async def execute(sql: str, **params: Any) -> None:
    engine = make_test_engine("admin")
    try:
        async with engine.begin() as conn:
            await conn.execute(text(sql), params)
    finally:
        await engine.dispose()