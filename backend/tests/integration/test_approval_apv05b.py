"""M5-APV-05B 审批抄送候选/详情只读字段集成测试（真实 PG + 租户 RLS 应用角色）。

覆盖：cc-candidates 权限矩阵（提交人/指定审批人/同租非指定教师/普通 todo 用户/跨租）、
候选资格过滤（active + 持 todo、排除提交人与停用账号）、姓名子串/通配符转义/limit+1 has_more、
详情 can_edit_cc 与 cc_recipients.display_name、PUT 响应姓名、终态 409 与拒绝审计。
"""

import os
from collections.abc import AsyncIterator, Iterator
from typing import Any, cast
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from tests.integration.test_approval_apv05 import (
    APV_CC,
    APV_ROLE_MANAGER,
    _audits,
    _seed_extras,
    _submit_leave,
    _user_id,
)
from tests.support.auth import login_tenant, seed_tenant_user
from tests.support.db import make_test_engine, upgrade_test_database
from tests.support.dsn import assert_test_database_dsn
from tests.support.leave_env import (
    B_TEACHER,
    COUNSELOR,
    HEAD_TEACHER,
    NO_PERM_APPROVER,
    OTHER_TEACHER,
    PASSWORD,
    SCHOOL_B,
    STUDENT,
    LeaveEnv,
    leave_env,
    login,
    make_client,
    rows,
)

pytestmark = [pytest.mark.integration]

APV_DISABLED = "apv-disabled-user"


@pytest.fixture(scope="module")
def migrated_database() -> Iterator[None]:
    admin_url = os.environ.get("TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("TEST_DATABASE_URL 未设置；先运行 scripts/test-stack.sh up 并导出 TEST_*")
    assert_test_database_dsn(admin_url)
    upgrade_test_database()
    yield


@pytest.fixture
async def env(
    migrated_database: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[LeaveEnv]:
    async with leave_env(monkeypatch) as value:
        yield value


async def _seed_candidates(env: LeaveEnv) -> None:
    await _seed_extras(env)
    engine = make_test_engine("admin")
    try:
        await seed_tenant_user(
            engine,
            school_code="SCH-LEAVE-A",
            login_id=APV_DISABLED,
            password=PASSWORD,
            user_type="teacher",
            status="disabled",
            permissions=("school.approval.todo",),
            scope_types=("school",),
        )
        async with engine.begin() as conn:
            names = {
                HEAD_TEACHER: "班主任甲",
                APV_CC: "抄送乙",
                APV_ROLE_MANAGER: "无待办丙",
                OTHER_TEACHER: "其他教师丁",
                "apv-super-admin": "超管戊",
                APV_DISABLED: "停用己",
                COUNSELOR: "辅导员庚",
                NO_PERM_APPROVER: "无请假权限辛",
            }
            for login_id, display_name in names.items():
                await conn.execute(
                    text(
                        "update users set display_name = :name "
                        "where tenant_id = :tid and login_id = :lid"
                    ),
                    {"name": display_name, "tid": env.tenant_a, "lid": login_id},
                )
    finally:
        await engine.dispose()


async def _candidates(
    client: AsyncClient,
    headers: dict[str, str],
    request_id: str,
    params: dict[str, str | int] | None = None,
) -> dict[str, Any]:
    response = await client.get(
        f"/api/v1/school/approvals/{request_id}/cc-candidates",
        headers=headers,
        params=params,
    )
    assert response.status_code == 200, response.text
    return cast(dict[str, Any], response.json())


@pytest.mark.asyncio
async def test_cc_candidates_permissions_filters_and_detail_flags(env: LeaveEnv) -> None:
    await _seed_candidates(env)
    cc_user_id = await _user_id(APV_CC)
    disabled_id = await _user_id(APV_DISABLED)
    role_manager_id = await _user_id(APV_ROLE_MANAGER)
    async with make_client() as client:
        student = await login(client, STUDENT)
        head = await login(client, HEAD_TEACHER)
        cc_user = await login(client, APV_CC)
        other_teacher = await login(client, OTHER_TEACHER)
        b_teacher = await login_tenant(
            client, school_code=SCHOOL_B, login_id=B_TEACHER, password=PASSWORD
        )
        request_id = await _submit_leave(client, student, env, "apv05b")

        # 1) 指定审批人可查候选：只含 active + 持 todo，排除提交人/停用/无 todo
        all_body = await _candidates(client, head, request_id)
        ids = {item["id"] for item in all_body["items"]}
        assert all_body["has_more"] is False
        assert str(cc_user_id) in ids
        assert str(disabled_id) not in ids
        assert str(role_manager_id) not in ids
        assert str(env.student_id) not in ids
        assert "login_id" not in all_body["items"][0]
        by_id = {item["id"]: item["display_name"] for item in all_body["items"]}
        assert by_id[str(cc_user_id)] == "抄送乙"

        searched = await _candidates(client, head, request_id, {"q": "抄送"})
        assert searched == {
            "items": [{"id": str(cc_user_id), "display_name": "抄送乙"}],
            "has_more": False,
        }
        wildcard = await _candidates(client, head, request_id, {"q": "%"})
        assert wildcard["items"] == []
        no_todo = await _candidates(client, head, request_id, {"q": "无待办"})
        assert no_todo["items"] == []
        limited = await _candidates(client, head, request_id, {"limit": 1})
        assert len(limited["items"]) == 1 and limited["has_more"] is True
        too_long = await client.get(
            f"/api/v1/school/approvals/{request_id}/cc-candidates",
            headers=head,
            params={"q": "长" * 51},
        )
        assert too_long.status_code == 422
        bad_limit = await client.get(
            f"/api/v1/school/approvals/{request_id}/cc-candidates",
            headers=head,
            params={"limit": 0},
        )
        assert bad_limit.status_code == 422
        # 成功的候选查询只读、不写拒绝审计
        assert await _audits("school.approval.cc.denied") == []

        # 2) 入口与待办列表同权限：学生提交人无 school.approval.todo 不能进管理端；
        #    普通 todo 用户/同租非指定教师 403 且写拒绝审计；跨租 404
        student_candidates = await client.get(
            f"/api/v1/school/approvals/{request_id}/cc-candidates", headers=student
        )
        assert student_candidates.status_code == 403
        assert "school.approval.todo" in student_candidates.text

        ordinary = await client.get(
            f"/api/v1/school/approvals/{request_id}/cc-candidates", headers=cc_user
        )
        assert ordinary.status_code == 403
        assert ordinary.json()["detail"]["code"] == "APPROVAL_CC_FORBIDDEN"
        non_assigned = await client.get(
            f"/api/v1/school/approvals/{request_id}/cc-candidates", headers=other_teacher
        )
        assert non_assigned.status_code == 403
        assert non_assigned.json()["detail"]["code"] == "APPROVAL_CC_FORBIDDEN"
        cross_tenant = await client.get(
            f"/api/v1/school/approvals/{request_id}/cc-candidates", headers=b_teacher
        )
        assert cross_tenant.status_code == 404
        assert cross_tenant.json()["detail"]["code"] == "APPROVAL_NOT_FOUND"
        denied = await _audits("school.approval.cc.denied")
        candidate_denied = [
            row
            for row in denied
            if row["metadata_json"].get("action") == "list_cc_candidates"
        ]
        assert len(candidate_denied) == 3
        assert any(row["metadata_json"]["code"] == "APPROVAL_CC_FORBIDDEN" for row in candidate_denied)
        assert any(row["metadata_json"]["code"] == "APPROVAL_NOT_FOUND" for row in candidate_denied)

        # 3) 详情 can_edit_cc：指定审批人 True；抄送人加入后 False；姓名下发
        head_detail = await client.get(f"/api/v1/school/approvals/{request_id}", headers=head)
        assert head_detail.status_code == 200
        assert head_detail.json()["can_edit_cc"] is True
        assert head_detail.json()["cc_recipients"] == []
        student_detail = await client.get(
            f"/api/v1/school/approvals/{request_id}", headers=student
        )
        assert student_detail.status_code == 403

        put_cc = await client.put(
            f"/api/v1/school/approvals/{request_id}/cc",
            headers=head,
            json={"user_ids": [str(cc_user_id)]},
        )
        assert put_cc.status_code == 200, put_cc.text
        assert put_cc.json()["recipients"] == [
            {
                "id": put_cc.json()["recipients"][0]["id"],
                "user_id": str(cc_user_id),
                "added_by": str(env.head_teacher_id),
                "created_at": put_cc.json()["recipients"][0]["created_at"],
                "display_name": "抄送乙",
            }
        ]
        cc_detail = await client.get(
            f"/api/v1/school/approvals/{request_id}", headers=cc_user
        )
        assert cc_detail.status_code == 200
        assert cc_detail.json()["can_edit_cc"] is False
        assert cc_detail.json()["cc_recipients"][0]["display_name"] == "抄送乙"
        head_after_cc = await client.get(
            f"/api/v1/school/approvals/{request_id}", headers=head
        )
        assert head_after_cc.json()["can_edit_cc"] is True
        assert head_after_cc.json()["cc_recipients"][0]["display_name"] == "抄送乙"

        # 4) 终态：详情 can_edit_cc=False；候选接口 409 且写拒绝审计
        approved = await client.post(
            f"/api/v1/school/approvals/{request_id}/approve",
            headers=head,
            json={},
        )
        assert approved.status_code == 200, approved.text
        decided_detail = await client.get(
            f"/api/v1/school/approvals/{request_id}", headers=head
        )
        assert decided_detail.json()["can_edit_cc"] is False
        decided_cc_detail = await client.get(
            f"/api/v1/school/approvals/{request_id}", headers=cc_user
        )
        assert decided_cc_detail.json()["can_edit_cc"] is False
        after_decided = await client.get(
            f"/api/v1/school/approvals/{request_id}/cc-candidates", headers=head
        )
        assert after_decided.status_code == 409
        assert after_decided.json()["detail"]["code"] == "APPROVAL_ALREADY_DECIDED"
        denied_after = await _audits("school.approval.cc.denied")
        assert any(
            row["metadata_json"]["code"] == "APPROVAL_ALREADY_DECIDED"
            for row in denied_after
        )
        assert await rows(
            "select count(*) as n from approval_cc_recipients where request_id = :rid",
            rid=request_id,
        ) == [{"n": 1}]


@pytest.mark.asyncio
async def test_account_termination_candidates_require_extra_permission(env: LeaveEnv) -> None:
    """终止审批：候选还须持 account_termination；仅 todo 用户不得进入候选池；详情 can_edit_cc 同源。"""
    await _seed_extras(env)
    engine = make_test_engine("admin")
    term_login = "apv-term-approver"
    type_id = str(uuid4())
    request_id = str(uuid4())
    try:
        await seed_tenant_user(
            engine,
            school_code="SCH-LEAVE-A",
            login_id=term_login,
            password=PASSWORD,
            user_type="teacher",
            permissions=("school.approval.todo", "school.approval.account_termination"),
            scope_types=("school",),
        )
        term_user_id = await _user_id(term_login)
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "insert into approval_types "
                    "(id, tenant_id, code, name, created_at, updated_at) "
                    "values (:id, :tid, 'ACCOUNT_TERMINATION', '账号删除/撤权审批', now(), now())"
                ),
                {"id": type_id, "tid": env.tenant_a},
            )
            await conn.execute(
                text(
                    "insert into approval_requests "
                    "(id, tenant_id, type_id, submitter_id, status, current_step, title, "
                    "payload_json, created_at, updated_at) values "
                    "(:id, :tid, :type_id, :submitter_id, 'PENDING', 1, '账号删除/撤权审批：测试', "
                    "cast(:payload as jsonb), now(), now())"
                ),
                {
                    "id": request_id,
                    "tid": env.tenant_a,
                    "type_id": type_id,
                    "submitter_id": env.student_id,
                    "payload": '{"login_id": "demo"}',
                },
            )
            await conn.execute(
                text(
                    "insert into approval_steps "
                    "(id, tenant_id, request_id, step_no, status, created_at, updated_at) "
                    "values (:id, :tid, :rid, 1, 'PENDING', now(), now())"
                ),
                {"id": str(uuid4()), "tid": env.tenant_a, "rid": request_id},
            )
            await conn.execute(
                text(
                    "update users set display_name = '终止审批人甲' "
                    "where tenant_id = :tid and login_id = :lid"
                ),
                {"tid": env.tenant_a, "lid": term_login},
            )
    finally:
        await engine.dispose()

    async with make_client() as client:
        term_user = await login(client, term_login)
        cc_only = await login(client, APV_CC)
        body = await _candidates(client, term_user, request_id)
        ids = {item["id"] for item in body["items"]}
        assert str(term_user_id) in ids
        assert str(await _user_id(APV_CC)) not in ids  # 仅 todo 不够
        assert str(env.student_id) not in ids  # 提交人排除
        detail = await client.get(f"/api/v1/school/approvals/{request_id}", headers=term_user)
        assert detail.status_code == 200
        assert detail.json()["can_edit_cc"] is True
        assert detail.json()["cc_recipients"] == []
        # 仅持 todo 的普通用户不能编辑，候选接口 403 且写拒绝审计
        forbidden = await client.get(
            f"/api/v1/school/approvals/{request_id}/cc-candidates", headers=cc_only
        )
        assert forbidden.status_code == 403
        assert forbidden.json()["detail"]["code"] == "APPROVAL_CC_FORBIDDEN"
        denied = await _audits("school.approval.cc.denied")
        assert len(denied) == 1
        assert denied[0]["metadata_json"]["action"] == "list_cc_candidates"