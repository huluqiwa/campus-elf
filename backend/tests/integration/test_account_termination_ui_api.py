"""M5-DEL-UI 集成测试：账号删除/撤权只读查询接口（TD-567）。

覆盖：C 端本人进度（只返回自己的申请、管理员发起的申请也可见、最小字段、权限任一/无权限 403）、
B 端列表筛选/游标分页/最小字段、详情时间线与删除证明字段过滤/跨租 404/权限任一、
管理员发起候选的 active/非本人/转义搜索/limit+1/权限与参数校验、成功读请求不写审计。
"""

import os
from collections.abc import AsyncIterator, Iterator
from uuid import uuid4

import pytest

from tests.integration.test_account_termination import (
    ADMIN,
    APPROVER1,
    B_STUDENT,
    SCHOOL_B,
    STUDENT,
    STUDENT_NOEMAIL,
    STUDENT_NOPERM,
    TODO_ONLY,
    TermEnv,
    _admin_submit,
    _client,
    _execute,
    _idem,
    _login,
    _rows,
    term_env,
)
from tests.support.db import upgrade_test_database
from tests.support.dsn import assert_test_database_dsn

pytestmark = [pytest.mark.integration]

B_ADMIN = "term-b-admin"


@pytest.fixture(scope="module")
def migrated_database() -> Iterator[None]:
    admin_url = os.environ.get("TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("TEST_DATABASE_URL 未设置；先启动测试栈并导出 TEST_*")
    assert_test_database_dsn(admin_url)
    upgrade_test_database()
    yield


@pytest.fixture
async def env(migrated_database: None, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[TermEnv]:
    async with term_env(monkeypatch) as value:
        yield value


async def _audit_count() -> int:
    rows = await _rows("select count(*)::int as c from audit_logs")
    return int(rows[0]["c"])


@pytest.mark.asyncio
async def test_my_terminations_self_and_admin_initiated_minimal_fields(env: TermEnv) -> None:
    async with _client() as client:
        student = await _login(client, STUDENT)
        created_self = await client.post(
            "/api/v1/campus/account-termination",
            headers={**student, **_idem("ui-me-self-0001")},
            json={"reason": "个人原因申请删除"},
        )
        assert created_self.status_code == 201, created_self.text
        self_id = created_self.json()["id"]

        bad_cursor = await client.get(
            "/api/v1/campus/account-termination/me",
            headers=student,
            params={"cursor": "not-a-cursor"},
        )
        assert bad_cursor.status_code == 422
        assert bad_cursor.json()["detail"]["code"] == "ACCOUNT_TERMINATION_CURSOR_INVALID"

        admin = await _login(client, ADMIN)
        created_admin = await _admin_submit(
            client, admin, env.student_noemail_id, "违规撤权演练", "ui-me-admin-0001"
        )
        assert created_admin.status_code == 201, created_admin.text
        admin_id = created_admin.json()["id"]

        resp = await client.get("/api/v1/campus/account-termination/me", headers=student)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert [item["id"] for item in body["items"]] == [self_id]
        assert body["next_cursor"] is None
        item = body["items"][0]
        assert set(item) == {
            "id",
            "status",
            "initiator_type",
            "retention_start_at",
            "retention_end_at",
            "freeze_started_at",
            "appeal_submitted_at",
            "created_at",
            "reject_reason",
            "events",
        }
        assert item["status"] == "PENDING_APPROVAL"
        assert item["initiator_type"] == "SELF"
        assert item["reject_reason"] is None
        assert len(item["events"]) == 1
        assert set(item["events"][0]) == {"event_type", "created_at"}
        assert item["events"][0]["event_type"] == "submitted"
        # 最小字段：不出现登录名、邮箱、操作人、原始理由或主体 id
        assert "term-student" not in resp.text
        assert "example.test" not in resp.text
        assert "requested_by" not in item
        assert "reason" not in item

        # 管理员发起的申请也会出现在被处理人自己的进度里，且不暴露发起人/理由
        noemail = await _login(client, STUDENT_NOEMAIL)
        resp_admin = await client.get("/api/v1/campus/account-termination/me", headers=noemail)
        assert resp_admin.status_code == 200, resp_admin.text
        assert [item["id"] for item in resp_admin.json()["items"]] == [admin_id]
        assert resp_admin.json()["items"][0]["initiator_type"] == "ADMIN"
        assert "term-admin" not in resp_admin.text
        assert "违规撤权演练" not in resp_admin.text
        assert "term-student-noemail" not in resp_admin.text

        # 无任一 C 端终止权限 → 403
        noperm = await _login(client, STUDENT_NOPERM)
        forbidden = await client.get("/api/v1/campus/account-termination/me", headers=noperm)
        assert forbidden.status_code == 403

        # 跨租用户看不到 A 租户申请
        b_student = await _login(client, B_STUDENT, school_code=SCHOOL_B)
        resp_b = await client.get("/api/v1/campus/account-termination/me", headers=b_student)
        assert resp_b.status_code == 200, resp_b.text
        assert resp_b.json()["items"] == []


@pytest.mark.asyncio
async def test_school_list_filters_pagination_and_detail_fields(env: TermEnv) -> None:
    async with _client() as client:
        student = await _login(client, STUDENT)
        admin = await _login(client, ADMIN)
        self_created = await client.post(
            "/api/v1/campus/account-termination",
            headers={**student, **_idem("ui-list-self-0001")},
            json={"reason": "个人原因"},
        )
        assert self_created.status_code == 201, self_created.text
        self_id = self_created.json()["id"]

        admin_created = await _admin_submit(
            client, admin, env.student_noemail_id, "违规撤权", "ui-list-admin-0001"
        )
        assert admin_created.status_code == 201, admin_created.text
        admin_term_id = admin_created.json()["id"]

        listing = await client.get("/api/v1/school/account-terminations", headers=admin)
        assert listing.status_code == 200, listing.text
        body = listing.json()
        assert len(body["items"]) == 2
        expected_keys = {
            "id",
            "status",
            "initiator_type",
            "subject_user_id",
            "subject_display_name",
            "subject_user_type",
            "requested_by",
            "requested_by_display_name",
            "retention_end_at",
            "created_at",
        }
        for item in body["items"]:
            assert set(item) == expected_keys
            assert item["status"] == "PENDING_APPROVAL"
            assert item["subject_display_name"] == "测试用户"
            assert item["requested_by_display_name"] == "测试用户"
        assert "term-student" not in listing.text
        assert "term-admin" not in listing.text
        assert "example.test" not in listing.text
        assert "login_id" not in listing.text
        assert "email" not in listing.text

        # 状态 / 发起方式筛选与非法参数信封
        by_self = await client.get(
            "/api/v1/school/account-terminations?initiator_type=SELF", headers=admin
        )
        assert by_self.status_code == 200, by_self.text
        assert [item["id"] for item in by_self.json()["items"]] == [self_id]
        by_admin = await client.get(
            "/api/v1/school/account-terminations?initiator_type=ADMIN", headers=admin
        )
        assert [item["id"] for item in by_admin.json()["items"]] == [admin_term_id]
        by_status = await client.get(
            "/api/v1/school/account-terminations?status=RETENTION_READONLY", headers=admin
        )
        assert by_status.json()["items"] == []
        bad_status = await client.get(
            "/api/v1/school/account-terminations?status=NOPE", headers=admin
        )
        assert bad_status.status_code == 422
        assert bad_status.json()["detail"]["code"] == "ACCOUNT_TERMINATION_FILTER_INVALID"
        bad_initiator = await client.get(
            "/api/v1/school/account-terminations?initiator_type=NOPE", headers=admin
        )
        assert bad_initiator.status_code == 422
        assert bad_initiator.json()["detail"]["code"] == "ACCOUNT_TERMINATION_FILTER_INVALID"

        # 游标分页不重不漏
        page1 = await client.get("/api/v1/school/account-terminations?limit=1", headers=admin)
        assert page1.status_code == 200, page1.text
        assert len(page1.json()["items"]) == 1
        cursor = page1.json()["next_cursor"]
        assert cursor is not None
        page2 = await client.get(
            "/api/v1/school/account-terminations",
            headers=admin,
            params={"limit": 1, "cursor": cursor},
        )
        assert page2.status_code == 200, page2.text
        assert len(page2.json()["items"]) == 1
        assert {page1.json()["items"][0]["id"], page2.json()["items"][0]["id"]} == {
            self_id,
            admin_term_id,
        }
        bad_cursor = await client.get(
            "/api/v1/school/account-terminations",
            headers=admin,
            params={"cursor": "not-a-cursor"},
        )
        assert bad_cursor.status_code == 422
        assert bad_cursor.json()["detail"]["code"] == "ACCOUNT_TERMINATION_CURSOR_INVALID"

        # 详情：理由/事件/时间线/审批单号，过滤删除证明内部字段
        detail = await client.get(f"/api/v1/school/account-terminations/{self_id}", headers=admin)
        assert detail.status_code == 200, detail.text
        detail_body = detail.json()
        assert detail_body["id"] == self_id
        assert detail_body["status"] == "PENDING_APPROVAL"
        assert detail_body["reason"] == "个人原因"
        assert detail_body["approval_request_id"] is not None
        assert detail_body["proof_generated_at"] is None
        assert detail_body["proof_backup_expiry_at"] is None
        assert len(detail_body["events"]) == 1
        assert set(detail_body["events"][0]) == {
            "event_type",
            "created_at",
            "actor_id",
            "actor_display_name",
            "reason",
        }
        assert detail_body["events"][0]["event_type"] == "submitted"
        assert detail_body["events"][0]["actor_display_name"] == "测试用户"
        assert detail_body["events"][0]["reason"] == "个人原因"
        assert "evidence_object_key" not in detail.text
        assert "scope_hash" not in detail.text
        assert "deletion_scope_json" not in detail.text
        assert "term-student" not in detail.text
        assert "example.test" not in detail.text

        # 持冻结/申诉权限但无 request 权限也可读列表/详情
        approver = await _login(client, APPROVER1)
        assert (
            await client.get("/api/v1/school/account-terminations", headers=approver)
        ).status_code == 200
        assert (
            await client.get(f"/api/v1/school/account-terminations/{self_id}", headers=approver)
        ).status_code == 200

        # 仅审批待办权限不可访问管理读接口，并留权限拒绝审计
        todo = await _login(client, TODO_ONLY)
        denied = await client.get("/api/v1/school/account-terminations", headers=todo)
        assert denied.status_code == 403
        denied_rows = await _rows(
            "select resource_id from audit_logs where action = 'auth.permission.denied' "
            "and actor_id = :uid order by sequence desc limit 1",
            uid=env.todo_only_id,
        )
        assert denied_rows
        assert "school.account_termination.request" in denied_rows[0]["resource_id"]

        # C 端用户不能读 B 端接口；跨租管理员看不到 A 租户详情（404）
        assert (
            await client.get("/api/v1/school/account-terminations", headers=student)
        ).status_code == 403
        b_admin = await _login(client, B_ADMIN, school_code=SCHOOL_B)
        b_list = await client.get("/api/v1/school/account-terminations", headers=b_admin)
        assert b_list.status_code == 200, b_list.text
        assert b_list.json()["items"] == []
        b_detail = await client.get(
            f"/api/v1/school/account-terminations/{self_id}", headers=b_admin
        )
        assert b_detail.status_code == 404
        assert b_detail.json()["detail"]["code"] == "ACCOUNT_TERMINATION_NOT_FOUND"
        missing = await client.get(f"/api/v1/school/account-terminations/{uuid4()}", headers=admin)
        assert missing.status_code == 404
        assert missing.json()["detail"]["code"] == "ACCOUNT_TERMINATION_NOT_FOUND"


@pytest.mark.asyncio
async def test_subject_candidates_scope_search_and_no_audit(env: TermEnv) -> None:
    await _execute("update users set display_name = '张%三' where id = :id", id=env.student_id)
    await _execute(
        "update users set display_name = '王_五' where id = :id", id=env.student_noemail_id
    )
    await _execute(
        "update users set display_name = '李\\四' where id = :id", id=env.student_noperm_id
    )
    await _execute("update users set display_name = NULL where id = :id", id=env.approver2_id)
    await _execute(
        "update users set display_name = '停用账号', status = 'disabled' where id = :id",
        id=env.todo_only_id,
    )

    async with _client() as client:
        admin = await _login(client, ADMIN)
        audit_before = await _audit_count()
        resp = await client.get(
            "/api/v1/school/account-terminations/subject-candidates", headers=admin
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        items = body["items"]
        assert items
        assert len(items) <= 20
        for item in items:
            assert set(item) == {"id", "display_name", "user_type"}
            assert item["id"] != str(env.admin_id)
            assert item["id"] != str(env.todo_only_id)
            assert item["id"] != str(env.b_student_id)
        assert "term-student" not in resp.text
        assert "example.test" not in resp.text
        assert "login_id" not in resp.text
        assert "email" not in resp.text
        # 显示名升序且 NULLS LAST：无显示名的账号排在最后
        assert items[-1]["id"] == str(env.approver2_id)
        assert items[-1]["display_name"] is None

        # 字面量 \ / % / _ 按转义匹配，不变成通配符
        percent = await client.get(
            "/api/v1/school/account-terminations/subject-candidates",
            headers=admin,
            params={"q": "%"},
        )
        assert percent.status_code == 200, percent.text
        assert [item["id"] for item in percent.json()["items"]] == [str(env.student_id)]
        underscore = await client.get(
            "/api/v1/school/account-terminations/subject-candidates",
            headers=admin,
            params={"q": "_"},
        )
        assert [item["id"] for item in underscore.json()["items"]] == [str(env.student_noemail_id)]
        backslash = await client.get(
            "/api/v1/school/account-terminations/subject-candidates",
            headers=admin,
            params={"q": "\\"},
        )
        assert backslash.status_code == 200, backslash.text
        assert [item["id"] for item in backslash.json()["items"]] == [str(env.student_noperm_id)]

        limited = await client.get(
            "/api/v1/school/account-terminations/subject-candidates",
            headers=admin,
            params={"limit": 1},
        )
        assert limited.status_code == 200, limited.text
        assert len(limited.json()["items"]) == 1
        assert limited.json()["has_more"] is True

        too_long = await client.get(
            "/api/v1/school/account-terminations/subject-candidates",
            headers=admin,
            params={"q": "a" * 51},
        )
        assert too_long.status_code == 422
        assert too_long.json()["detail"]["code"] == "ACCOUNT_TERMINATION_CANDIDATE_QUERY_INVALID"
        bad_limit = await client.get(
            "/api/v1/school/account-terminations/subject-candidates",
            headers=admin,
            params={"limit": 0},
        )
        assert bad_limit.status_code == 422

        # 成功只读请求不写审计
        assert await _audit_count() == audit_before

        # 无 request 权限（冻结/申诉）不能查发起候选
        approver = await _login(client, APPROVER1)
        denied = await client.get(
            "/api/v1/school/account-terminations/subject-candidates", headers=approver
        )
        assert denied.status_code == 403
        assert denied.json()["detail"] == "缺少权限：school.account_termination.request"
