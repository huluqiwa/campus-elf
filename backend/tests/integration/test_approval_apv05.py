"""M5-APV-05 审批中心收尾后端集成测试（真实 PG + 租户 RLS 应用角色）。

覆盖：抄送设置/列表/详情/权限过滤/拒绝审计、超时配置读写与权限、系统站内信与
投递/outbox、超时 worker 24h/48h 边界与幂等、无收件人降级、分页 >50、升级回退。
"""

import os
from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from app.approval.timeout import process_due_approval_timeouts
from app.db.session import db_session
from app.messaging.service import create_system_message_in_session
from tests.support.auth import login_tenant, seed_tenant_user
from tests.support.db import make_test_engine, upgrade_test_database
from tests.support.dsn import assert_test_database_dsn
from tests.support.leave_env import (
    B_TEACHER,
    HEAD_TEACHER,
    OTHER_TEACHER,
    PASSWORD,
    SCHOOL_A,
    SCHOOL_B,
    STUDENT,
    STUDENT_OTHER,
    LeaveEnv,
    execute,
    leave_env,
    login,
    make_client,
    rows,
)

pytestmark = [pytest.mark.integration]

REASON = (
    "因家庭事务需要回家处理并遵医嘱休息，特此申请请假三天，请老师审批。"
    "本人承诺按时返校并补上落下的课程内容，感谢老师批准。"
)
START = "2026-12-20"
END = "2026-12-22"
DAYS = 3

APV_SUPER = "apv-super-admin"
APV_CC = "apv-cc-user"
APV_ROLE_MANAGER = "apv-role-manager"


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


async def _user_id(login_id: str) -> UUID:
    result = await rows(
        "select id from users where login_id = :lid", lid=login_id
    )
    assert result, f"账号未种子化：{login_id}"
    return UUID(str(result[0]["id"]))


async def _seed_extras(env: LeaveEnv) -> None:
    """补种：超管（内置角色绑定）、抄送人、role.manage 回退用户；给部分账号登记邮箱。"""

    engine = make_test_engine("admin")
    try:
        for login_id, user_type, perms in (
            (APV_SUPER, "school_admin", ()),
            (APV_CC, "teacher", ("school.approval.todo",)),
            (APV_ROLE_MANAGER, "school_admin", ("school.role.manage",)),
        ):
            await seed_tenant_user(
                engine,
                school_code=SCHOOL_A,
                login_id=login_id,
                password=PASSWORD,
                user_type=user_type,
                permissions=perms,
                scope_types=("school",),
            )
        async with engine.begin() as conn:
            await conn.execute(
                text("select seed_builtin_roles(:tid)"), {"tid": env.tenant_a}
            )
            role_id = await conn.scalar(
                text(
                    "select id from roles where tenant_id = :tid and code = 'school_super_admin'"
                ),
                {"tid": env.tenant_a},
            )
            super_id = await conn.scalar(
                text("select id from users where tenant_id = :tid and login_id = :lid"),
                {"tid": env.tenant_a, "lid": APV_SUPER},
            )
            assert role_id is not None and super_id is not None
            await conn.execute(
                text(
                    "insert into user_roles (id, tenant_id, user_id, role_id) "
                    "values (gen_random_uuid(), :tid, :uid, :rid)"
                ),
                {"tid": env.tenant_a, "uid": super_id, "rid": role_id},
            )
            await conn.execute(
                text(
                    "update users set email = 'head@apv05.test' where id = :uid"
                ),
                {"uid": env.head_teacher_id},
            )
            await conn.execute(
                text(
                    "update users set email = 'cc@apv05.test' where tenant_id = :tid "
                    "and login_id = :lid"
                ),
                {"tid": env.tenant_a, "lid": APV_CC},
            )
    finally:
        await engine.dispose()


def _payload(env: LeaveEnv) -> dict[str, Any]:
    return {
        "approver_id": str(env.head_teacher_id),
        "reason": REASON,
        "days": DAYS,
        "start_date": START,
        "end_date": END,
    }


async def _submit_leave(
    client: AsyncClient, student_headers: dict[str, str], env: LeaveEnv, suffix: str
) -> str:
    created = await client.post(
        "/api/v1/campus/leaves",
        headers={**student_headers, "Idempotency-Key": f"apv-draft-{suffix}"},
        json=_payload(env),
    )
    assert created.status_code == 201, created.text
    leave_id = created.json()["id"]
    submitted = await client.post(
        f"/api/v1/campus/leaves/{leave_id}/submit",
        headers={**student_headers, "Idempotency-Key": f"apv-submit-{suffix}"},
    )
    assert submitted.status_code == 200, submitted.text
    approval_id = submitted.json()["approval_request_id"]
    assert approval_id
    return str(approval_id)


async def _messages(
    *, template_code: str | None = None, receiver_id: UUID | None = None
) -> list[Any]:
    clauses = ["true"]
    params: dict[str, Any] = {}
    if template_code is not None:
        clauses.append("m.template_code = :tpl")
        params["tpl"] = template_code
    if receiver_id is not None:
        clauses.append("m.receiver_id = :rid")
        params["rid"] = receiver_id
    return await rows(
        "select m.id, m.thread_id, m.sender_id, m.sender_platform_id, m.receiver_id, "
        "m.template_code, m.idempotency_key, m.content, m.request_hash, "
        "t.channel, t.source_tenant_id, t.created_by, t.created_by_platform_id "
        "from messages m join message_threads t on t.id = m.thread_id "
        "where " + " and ".join(clauses) + " order by m.created_at asc, m.id asc",
        **params,
    )


async def _audits(action: str) -> list[Any]:
    return await rows(
        "select action, actor_realm, actor_id, result, resource_type, resource_id, "
        "metadata_json, request_id from audit_logs where action = :action "
        "order by sequence asc",
        action=action,
    )


@pytest.mark.asyncio
async def test_cc_flow_notifications_detail_and_filters(env: LeaveEnv) -> None:
    """提交→抄送→列表筛选→抄送人只读→审批通过通知；非 PENDING/越权写拒绝审计。"""

    await _seed_extras(env)
    cc_user_id = await _user_id(APV_CC)
    other_teacher_id = await _user_id(OTHER_TEACHER)
    role_manager_id = await _user_id(APV_ROLE_MANAGER)
    async with make_client() as client:
        student_headers = await login(client, STUDENT)
        head_headers = await login(client, HEAD_TEACHER)
        cc_headers = await login(client, APV_CC)
        other_student_headers = await login(client, STUDENT_OTHER)
        other_teacher_headers = await login(client, OTHER_TEACHER)
        b_teacher_headers = await login_tenant(
            client, school_code=SCHOOL_B, login_id=B_TEACHER, password=PASSWORD
        )

        request_id = await _submit_leave(client, student_headers, env, "cc")

        # 0) 越权边界：同租持 leave 权限但非本单指定审批人的教师不能改抄送/看详情；
        #    跨租教师 PUT/GET 一律 404。
        other_teacher_put = await client.put(
            f"/api/v1/school/approvals/{request_id}/cc",
            headers=other_teacher_headers,
            json={"user_ids": [str(other_teacher_id)]},
        )
        assert other_teacher_put.status_code == 403
        assert other_teacher_put.json()["detail"]["code"] == "APPROVAL_CC_FORBIDDEN"
        assert await rows(
            "select id from approval_cc_recipients where request_id = :rid", rid=request_id
        ) == []
        other_detail = await client.get(
            f"/api/v1/school/approvals/{request_id}", headers=other_teacher_headers
        )
        assert other_detail.status_code == 404
        cross_tenant_put = await client.put(
            f"/api/v1/school/approvals/{request_id}/cc",
            headers=b_teacher_headers,
            json={"user_ids": [str(other_teacher_id)]},
        )
        assert cross_tenant_put.status_code == 404
        assert cross_tenant_put.json()["detail"]["code"] == "APPROVAL_NOT_FOUND"
        assert (
            await client.get(f"/api/v1/school/approvals/{request_id}", headers=b_teacher_headers)
        ).status_code == 404

        # 1) 提交通知：可审批人收到 APPROVAL_TODO 系统站内信 + 线程/投递/outbox/审计
        todo_rows = await _messages(template_code="APPROVAL_TODO", receiver_id=env.head_teacher_id)
        assert len(todo_rows) == 1, todo_rows
        todo = todo_rows[0]
        assert todo["sender_id"] is None
        assert todo["sender_platform_id"] is None
        assert todo["channel"] == "TENANT"
        assert str(todo["source_tenant_id"]) == str(env.tenant_a)
        assert todo["created_by"] is None and todo["created_by_platform_id"] is None
        assert todo["idempotency_key"] == f"approval-todo:{request_id}:{env.head_teacher_id}"
        assert len(todo["idempotency_key"].encode("utf-8")) <= 128
        assert REASON[:12] not in todo["content"]
        assert "张三" not in todo["content"]
        assert "head@apv05.test" not in todo["content"]
        deliveries = await rows(
            "select id, channel, status from message_deliveries where message_id = :mid",
            mid=todo["id"],
        )
        assert len(deliveries) == 1 and deliveries[0]["channel"] == "EMAIL"
        outbox = await rows(
            "select event_type, status from outbox_events "
            "where payload_json->>'message_id' = :mid",
            mid=str(todo["id"]),
        )
        assert len(outbox) == 1 and outbox[0]["event_type"] == "message.deliver.email"
        sent_audits = await _audits("school.message.sent")
        todo_audit = next(
            row
            for row in sent_audits
            if row["metadata_json"].get("message_id") == str(todo["id"])
        )
        assert todo_audit["actor_realm"] == "system"
        assert todo_audit["actor_id"] is None
        assert todo_audit["metadata_json"]["system"] is True
        assert todo_audit["metadata_json"]["template_code"] == "APPROVAL_TODO"
        assert REASON[:10] not in str(todo_audit)

        # 2) 审批人设置抄送：新增人收到 APPROVAL_CC_ADDED + 审计
        put_cc = await client.put(
            f"/api/v1/school/approvals/{request_id}/cc",
            headers=head_headers,
            json={"user_ids": [str(cc_user_id)]},
        )
        assert put_cc.status_code == 200, put_cc.text
        assert [item["user_id"] for item in put_cc.json()["recipients"]] == [
            str(cc_user_id)
        ]
        cc_rows = await rows(
            "select user_id, added_by from approval_cc_recipients "
            "where request_id = :rid",
            rid=request_id,
        )
        assert len(cc_rows) == 1 and cc_rows[0]["user_id"] == cc_user_id
        assert cc_rows[0]["added_by"] == env.head_teacher_id
        cc_added = await _messages(
            template_code="APPROVAL_CC_ADDED", receiver_id=cc_user_id
        )
        assert len(cc_added) == 1
        assert cc_added[0]["idempotency_key"].startswith(
            f"approval-cc-added:{request_id}:"
        )
        cc_audits = await _audits("school.approval.cc.updated")
        assert len(cc_audits) == 1
        assert cc_audits[0]["actor_id"] == env.head_teacher_id
        assert cc_audits[0]["metadata_json"]["added_user_ids"] == [str(cc_user_id)]
        assert cc_audits[0]["metadata_json"]["total_recipients"] == 1

        # 3) 抄送人 GET /cc + 详情只读；不能审批
        cc_list = await client.get(
            "/api/v1/school/approvals/cc",
            headers=cc_headers,
            params={"type_code": "LEAVE"},
        )
        assert cc_list.status_code == 200, cc_list.text
        assert [item["id"] for item in cc_list.json()["items"]] == [request_id]
        filtered_empty = await client.get(
            "/api/v1/school/approvals/cc",
            headers=cc_headers,
            params={"type_code": "KB_DOCUMENT"},
        )
        assert filtered_empty.status_code == 200
        assert filtered_empty.json()["items"] == []
        bad_filter = await client.get(
            "/api/v1/school/approvals/cc",
            headers=cc_headers,
            params={"status": "PENDING"},
        )
        assert bad_filter.status_code == 422
        assert bad_filter.json()["detail"]["code"] == "APPROVAL_FILTER_INVALID"
        bad_type = await client.get(
            "/api/v1/school/approvals/todo",
            headers=head_headers,
            params={"type_code": "UNKNOWN"},
        )
        assert bad_type.status_code == 422
        assert bad_type.json()["detail"]["code"] == "APPROVAL_FILTER_INVALID"
        todo_with_status = await client.get(
            "/api/v1/school/approvals/todo",
            headers=head_headers,
            params={"status": "APPROVED"},
        )
        assert todo_with_status.status_code == 422
        assert todo_with_status.json()["detail"]["code"] == "APPROVAL_FILTER_INVALID"
        todo_filtered = await client.get(
            "/api/v1/school/approvals/todo",
            headers=head_headers,
            params={"type_code": "LEAVE"},
        )
        assert todo_filtered.status_code == 200
        assert [item["id"] for item in todo_filtered.json()["items"]] == [request_id]
        todo_kb = await client.get(
            "/api/v1/school/approvals/todo",
            headers=head_headers,
            params={"type_code": "KB_DOCUMENT"},
        )
        assert todo_kb.status_code == 200 and todo_kb.json()["items"] == []

        detail = await client.get(
            f"/api/v1/school/approvals/{request_id}", headers=cc_headers
        )
        assert detail.status_code == 200, detail.text
        body = detail.json()
        assert [r["user_id"] for r in body["cc_recipients"]] == [str(cc_user_id)]
        assert body["steps"][0]["reminded_at"] is None
        assert body["steps"][0]["escalated_at"] is None
        cannot_approve = await client.post(
            f"/api/v1/school/approvals/{request_id}/approve",
            headers=cc_headers,
            json={},
        )
        assert cannot_approve.status_code == 403

        # 4) 越权/非法抄送写 cc.denied 且无副作用
        forbidden = await client.put(
            f"/api/v1/school/approvals/{request_id}/cc",
            headers=other_student_headers,
            json={"user_ids": [str(cc_user_id)]},
        )
        assert forbidden.status_code == 403
        assert forbidden.json()["detail"]["code"] == "APPROVAL_CC_FORBIDDEN"
        too_many = [str(uuid4()) for _ in range(21)] + [str(cc_user_id)]
        limit_hit = await client.put(
            f"/api/v1/school/approvals/{request_id}/cc",
            headers=head_headers,
            json={"user_ids": too_many},
        )
        assert limit_hit.status_code == 422
        assert limit_hit.json()["detail"]["code"] == "APPROVAL_CC_LIMIT_EXCEEDED"
        self_cc = await client.put(
            f"/api/v1/school/approvals/{request_id}/cc",
            headers=head_headers,
            json={"user_ids": [str(env.student_id)]},
        )
        assert self_cc.status_code == 422
        assert self_cc.json()["detail"]["code"] == "APPROVAL_CC_RECIPIENT_INVALID"
        no_todo_cc = await client.put(
            f"/api/v1/school/approvals/{request_id}/cc",
            headers=head_headers,
            json={"user_ids": [str(role_manager_id)]},
        )
        assert no_todo_cc.status_code == 422
        assert no_todo_cc.json()["detail"]["code"] == "APPROVAL_CC_RECIPIENT_INVALID"
        missing_user_ids = await client.put(
            f"/api/v1/school/approvals/{request_id}/cc",
            headers=head_headers,
            json={},
        )
        assert missing_user_ids.status_code == 422
        denied_cc = await _audits("school.approval.cc.denied")
        codes = {row["metadata_json"]["code"] for row in denied_cc}
        assert {
            "APPROVAL_CC_FORBIDDEN",
            "APPROVAL_CC_LIMIT_EXCEEDED",
            "APPROVAL_CC_RECIPIENT_INVALID",
            "APPROVAL_NOT_FOUND",
        } <= codes
        assert len(
            await rows(
                "select id from approval_cc_recipients where request_id = :rid",
                rid=request_id,
            )
        ) == 1

        # 5) 审批通过：提交人收到 APPROVAL_APPROVED，抄送人收到 APPROVAL_CC_DECIDED
        approved = await client.post(
            f"/api/v1/school/approvals/{request_id}/approve",
            headers=head_headers,
            json={},
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "APPROVED"
        student_msg = await _messages(
            template_code="APPROVAL_APPROVED", receiver_id=env.student_id
        )
        assert len(student_msg) == 1
        assert "张三" not in student_msg[0]["content"]
        cc_decided = await _messages(
            template_code="APPROVAL_CC_DECIDED", receiver_id=cc_user_id
        )
        assert len(cc_decided) == 1
        assert "张三" not in cc_decided[0]["content"]
        assert cc_decided[0]["idempotency_key"] == (
            f"approval-cc-decided:{request_id}:{cc_user_id}"
        )
        assert REASON[:12] not in cc_decided[0]["content"]

        # 6) 终态后改抄送 409 且写拒绝审计
        late = await client.put(
            f"/api/v1/school/approvals/{request_id}/cc",
            headers=head_headers,
            json={"user_ids": []},
        )
        assert late.status_code == 409
        assert late.json()["detail"]["code"] == "APPROVAL_ALREADY_DECIDED"
        assert any(
            row["metadata_json"]["code"] == "APPROVAL_ALREADY_DECIDED"
            for row in await _audits("school.approval.cc.denied")
        )
        done_filtered = await client.get(
            "/api/v1/school/approvals/done",
            headers=head_headers,
            params={"type_code": "LEAVE", "status": "APPROVED"},
        )
        assert done_filtered.status_code == 200
        assert [item["id"] for item in done_filtered.json()["items"]] == [request_id]
        cc_done = await client.get(
            "/api/v1/school/approvals/cc",
            headers=cc_headers,
            params={"type_code": "LEAVE", "status": "APPROVED"},
        )
        assert cc_done.status_code == 200
        assert [item["id"] for item in cc_done.json()["items"]] == [request_id]


@pytest.mark.asyncio
async def test_approval_type_config_permissions_defaults_and_audit(
    env: LeaveEnv,
) -> None:
    """超时配置 GET 合成默认值不落库；非超管 403 写 type.denied；非法值 422；成功更新写审计。"""

    await _seed_extras(env)
    async with make_client() as client:
        super_headers = await login(client, APV_SUPER)
        head_headers = await login(client, HEAD_TEACHER)

        initial = await client.get(
            "/api/v1/school/approval-types", headers=super_headers
        )
        assert initial.status_code == 200, initial.text
        items = initial.json()
        assert [item["code"] for item in items] == [
            "KB_DOCUMENT",
            "LEAVE",
            "ACCOUNT_TERMINATION",
        ]
        assert all(
            item["remind_after_hours"] == 24
            and item["escalate_after_hours"] == 48
            for item in items
        )
        assert (await rows("select id from approval_types")) == []

        forbidden_get = await client.get(
            "/api/v1/school/approval-types", headers=head_headers
        )
        assert forbidden_get.status_code == 403
        forbidden_put = await client.put(
            "/api/v1/school/approval-types/LEAVE",
            headers=head_headers,
            json={
                "remind_after_hours": 12,
                "escalate_after_hours": 36,
                "reason": "尝试越权修改",
            },
        )
        assert forbidden_put.status_code == 403
        denied = await _audits("school.approval.type.denied")
        assert any(
            row["actor_id"] == env.head_teacher_id
            and row["metadata_json"]["code"] == "AUTH_PERMISSION_DENIED"
            and row["metadata_json"]["action"] == "view_config"
            for row in denied
        )
        assert any(
            row["actor_id"] == env.head_teacher_id
            and row["metadata_json"]["code"] == "AUTH_PERMISSION_DENIED"
            and row["metadata_json"]["action"] == "update_config"
            for row in denied
        )

        invalid = await client.put(
            "/api/v1/school/approval-types/LEAVE",
            headers=super_headers,
            json={
                "remind_after_hours": 48,
                "escalate_after_hours": 24,
                "reason": "非法阈值",
            },
        )
        assert invalid.status_code == 422
        assert invalid.json()["detail"]["code"] == "APPROVAL_TIMEOUT_CONFIG_INVALID"
        blank_reason = await client.put(
            "/api/v1/school/approval-types/LEAVE",
            headers=super_headers,
            json={
                "remind_after_hours": 12,
                "escalate_after_hours": 36,
                "reason": "   ",
            },
        )
        assert blank_reason.status_code == 422
        assert blank_reason.json()["detail"]["code"] == "APPROVAL_CONFIG_REASON_INVALID"
        unknown_type = await client.put(
            "/api/v1/school/approval-types/UNKNOWN",
            headers=super_headers,
            json={
                "remind_after_hours": 12,
                "escalate_after_hours": 36,
                "reason": "类型不存在",
            },
        )
        assert unknown_type.status_code == 404
        assert unknown_type.json()["detail"]["code"] == "APPROVAL_TYPE_NOT_FOUND"
        assert (await rows("select id from approval_types")) == []
        denied = await _audits("school.approval.type.denied")
        assert {
            row["metadata_json"]["code"] for row in denied
        } >= {
            "AUTH_PERMISSION_DENIED",
            "APPROVAL_TIMEOUT_CONFIG_INVALID",
            "APPROVAL_CONFIG_REASON_INVALID",
            "APPROVAL_TYPE_NOT_FOUND",
        }

        updated = await client.put(
            "/api/v1/school/approval-types/LEAVE",
            headers=super_headers,
            json={
                "remind_after_hours": 12,
                "escalate_after_hours": 36,
                "reason": "压缩请假审批时限",
            },
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["remind_after_hours"] == 12
        assert updated.json()["escalate_after_hours"] == 36
        type_rows = await rows(
            "select code, remind_after_hours, escalate_after_hours from approval_types "
            "where tenant_id = :tid",
            tid=env.tenant_a,
        )
        assert len(type_rows) == 1
        assert type_rows[0]["code"] == "LEAVE"
        assert type_rows[0]["remind_after_hours"] == 12
        assert type_rows[0]["escalate_after_hours"] == 36
        updated_audits = await _audits("school.approval.type.updated")
        assert len(updated_audits) == 1
        assert updated_audits[0]["actor_id"] == await _user_id(APV_SUPER)
        metadata = updated_audits[0]["metadata_json"]
        assert metadata["before"] == {
            "remind_after_hours": 24,
            "escalate_after_hours": 48,
        }
        assert metadata["after"] == {
            "remind_after_hours": 12,
            "escalate_after_hours": 36,
        }
        assert metadata["reason"] == "压缩请假审批时限"

        after_list = await client.get(
            "/api/v1/school/approval-types", headers=super_headers
        )
        by_code = {item["code"]: item for item in after_list.json()}
        assert by_code["LEAVE"]["remind_after_hours"] == 12
        assert by_code["KB_DOCUMENT"]["remind_after_hours"] == 24
        assert len(await rows("select id from approval_types")) == 1


@pytest.mark.asyncio
async def test_timeout_worker_reminds_escalates_once_and_handles_direct_48h(
    env: LeaveEnv,
) -> None:
    """24h 催办一次→48h 升级一次；直接 49h 只发升级并补记 reminded_at；重跑不重复。"""

    await _seed_extras(env)
    super_id = await _user_id(APV_SUPER)
    async with make_client() as client:
        student_headers = await login(client, STUDENT)
        request_id = await _submit_leave(client, student_headers, env, "timeout")

    await execute(
        "update approval_requests set created_at = now() - interval '25 hours' "
        "where id = :rid",
        rid=request_id,
    )
    first = await process_due_approval_timeouts(tenant_ids=[env.tenant_a])
    assert first == {
        "tenants": 1,
        "candidates": 1,
        "reminded": 1,
        "escalated": 0,
        "skipped": 0,
        "failed": 0,
    }
    step_rows = await rows(
        "select reminded_at, escalated_at from approval_steps where request_id = :rid",
        rid=request_id,
    )
    assert step_rows[0]["reminded_at"] is not None
    assert step_rows[0]["escalated_at"] is None
    reminders = await _messages(
        template_code="APPROVAL_TIMEOUT_REMINDER", receiver_id=env.head_teacher_id
    )
    assert len(reminders) == 1
    assert reminders[0]["idempotency_key"] == (
        f"approval-timeout-remind:{request_id}:1:{env.head_teacher_id}"
    )
    reminded_audits = await _audits("school.approval.timeout.reminded")
    assert len(reminded_audits) == 1
    assert reminded_audits[0]["actor_realm"] == "system"
    assert reminded_audits[0]["actor_id"] is None
    assert reminded_audits[0]["metadata_json"]["notified"] is True
    assert reminded_audits[0]["metadata_json"]["step_no"] == 1

    second = await process_due_approval_timeouts(tenant_ids=[env.tenant_a])
    assert second["candidates"] == 0
    assert len(
        await _messages(
            template_code="APPROVAL_TIMEOUT_REMINDER", receiver_id=env.head_teacher_id
        )
    ) == 1
    assert len(await _audits("school.approval.timeout.reminded")) == 1

    await execute(
        "update approval_requests set created_at = now() - interval '49 hours' "
        "where id = :rid",
        rid=request_id,
    )
    escalated_run = await process_due_approval_timeouts(tenant_ids=[env.tenant_a])
    assert escalated_run["escalated"] == 1
    assert escalated_run["reminded"] == 0
    step_rows = await rows(
        "select reminded_at, escalated_at from approval_steps where request_id = :rid",
        rid=request_id,
    )
    assert step_rows[0]["reminded_at"] is not None
    assert step_rows[0]["escalated_at"] is not None
    escalated_messages = await _messages(
        template_code="APPROVAL_TIMEOUT_ESCALATED", receiver_id=super_id
    )
    assert len(escalated_messages) == 1
    assert len(
        await _messages(template_code="APPROVAL_TIMEOUT_ESCALATED", receiver_id=env.head_teacher_id)
    ) == 0
    assert len(await _audits("school.approval.timeout.escalated")) == 1

    again = await process_due_approval_timeouts(tenant_ids=[env.tenant_a])
    assert again["candidates"] == 0
    assert len(
        await _messages(
            template_code="APPROVAL_TIMEOUT_ESCALATED", receiver_id=super_id
        )
    ) == 1

    # 直接超过 48h（首次扫描）只发升级，同步补记 reminded_at
    async with make_client() as client:
        student_headers = await login(client, STUDENT)
        second_request = await _submit_leave(client, student_headers, env, "direct")
    await execute(
        "update approval_requests set created_at = now() - interval '49 hours' "
        "where id = :rid",
        rid=second_request,
    )
    direct_run = await process_due_approval_timeouts(tenant_ids=[env.tenant_a])
    assert direct_run["escalated"] == 1
    assert direct_run["reminded"] == 0
    direct_step = await rows(
        "select reminded_at, escalated_at from approval_steps where request_id = :rid",
        rid=second_request,
    )
    assert direct_step[0]["reminded_at"] is not None
    assert direct_step[0]["escalated_at"] is not None
    assert len(
        await _messages(
            template_code="APPROVAL_TIMEOUT_REMINDER", receiver_id=env.head_teacher_id
        )
    ) == 1
    assert len(
        await _messages(
            template_code="APPROVAL_TIMEOUT_ESCALATED", receiver_id=super_id
        )
    ) == 2


@pytest.mark.asyncio
async def test_timeout_worker_no_recipient_records_once_and_falls_back(
    env: LeaveEnv,
) -> None:
    """无收件人落时间戳 + notified=false 不重复刷审计；超管不可用时按 role.manage 回退。"""

    await _seed_extras(env)
    role_manager_id = await _user_id(APV_ROLE_MANAGER)
    super_id = await _user_id(APV_SUPER)
    async with make_client() as client:
        student_headers = await login(client, STUDENT)
        request_id = await _submit_leave(client, student_headers, env, "norecip")
    await execute(
        "update users set status = 'disabled' where id = :uid",
        uid=env.head_teacher_id,
    )
    await execute(
        "update approval_requests set created_at = now() - interval '25 hours' "
        "where id = :rid",
        rid=request_id,
    )
    run = await process_due_approval_timeouts(tenant_ids=[env.tenant_a])
    assert run["reminded"] == 1
    step_row = await rows(
        "select reminded_at from approval_steps where request_id = :rid",
        rid=request_id,
    )
    assert step_row[0]["reminded_at"] is not None
    assert len(
        await _messages(template_code="APPROVAL_TIMEOUT_REMINDER")
    ) == 0
    reminder_audits = await _audits("school.approval.timeout.reminded")
    assert len(reminder_audits) == 1
    assert reminder_audits[0]["metadata_json"]["notified"] is False
    assert reminder_audits[0]["metadata_json"]["notified_count"] == 0
    assert reminder_audits[0]["metadata_json"]["skipped_reason"] == "NO_ACTIVE_RECIPIENT"
    rerun = await process_due_approval_timeouts(tenant_ids=[env.tenant_a])
    assert rerun["candidates"] == 0
    assert len(await _audits("school.approval.timeout.reminded")) == 1

    # 回退：禁用超管后，48h 升级给持 school.role.manage 的用户
    await execute(
        "update users set status = 'disabled' where id = :uid", uid=super_id
    )
    async with make_client() as client:
        # 重新启用审批人以便提交第二张单；提交后再禁用以避免催办干扰
        await execute(
            "update users set status = 'active' where id = :uid",
            uid=env.head_teacher_id,
        )
        student_headers = await login(client, STUDENT)
        fallback_request = await _submit_leave(
            client, student_headers, env, "fallback"
        )
    await execute(
        "update users set status = 'disabled' where id = :uid",
        uid=env.head_teacher_id,
    )
    await execute(
        "update approval_requests set created_at = now() - interval '49 hours' "
        "where id = :rid",
        rid=fallback_request,
    )
    fallback_run = await process_due_approval_timeouts(tenant_ids=[env.tenant_a])
    assert fallback_run["escalated"] == 1
    fallback_messages = await _messages(
        template_code="APPROVAL_TIMEOUT_ESCALATED", receiver_id=role_manager_id
    )
    assert len(fallback_messages) == 1
    assert len(
        await _messages(template_code="APPROVAL_TIMEOUT_ESCALATED", receiver_id=super_id)
    ) == 0


@pytest.mark.asyncio
async def test_timeout_worker_paginates_beyond_50_real_db(env: LeaveEnv) -> None:
    """真实库 51 条同租 PENDING 单跨两页 keyset 扫描：不重不漏、各落一次时间戳与消息。"""

    await _seed_extras(env)
    type_rows = await rows(
        "select id from approval_types where tenant_id = :tid and code = 'LEAVE'",
        tid=env.tenant_a,
    )
    if not type_rows:
        await execute(
            "insert into approval_types (id, tenant_id, code, name) "
            "values (gen_random_uuid(), :tid, 'LEAVE', '请假审批')",
            tid=env.tenant_a,
        )
        type_rows = await rows(
            "select id from approval_types where tenant_id = :tid and code = 'LEAVE'",
            tid=env.tenant_a,
        )
    type_id = type_rows[0]["id"]
    await execute(
        "with new_requests as ("
        " insert into approval_requests (id, tenant_id, type_id, submitter_id, "
        " status, current_step, title, created_at, updated_at) "
        " select gen_random_uuid(), :tid, :type_id, :submitter, 'PENDING', 1, "
        " '分页测试-' || gs, "
        " now() - interval '25 hours' - (gs || ' seconds')::interval, now() "
        " from generate_series(1, 51) gs returning id"
        ") "
        "insert into approval_steps (id, tenant_id, request_id, step_no, status, approver_id) "
        "select gen_random_uuid(), :tid, id, 1, 'PENDING', :approver from new_requests",
        tid=env.tenant_a,
        type_id=type_id,
        submitter=env.student_id,
        approver=env.head_teacher_id,
    )
    result = await process_due_approval_timeouts(tenant_ids=[env.tenant_a])
    assert result == {
        "tenants": 1,
        "candidates": 51,
        "reminded": 51,
        "escalated": 0,
        "skipped": 0,
        "failed": 0,
    }
    marked = await rows(
        "select count(*) as n from approval_steps where reminded_at is not null"
    )
    assert marked[0]["n"] == 51
    audits = await _audits("school.approval.timeout.reminded")
    assert len(audits) == 51
    reminders = await _messages(
        template_code="APPROVAL_TIMEOUT_REMINDER", receiver_id=env.head_teacher_id
    )
    assert len(reminders) == 51
    assert len({row["idempotency_key"] for row in reminders}) == 51
    rerun = await process_due_approval_timeouts(tenant_ids=[env.tenant_a])
    assert rerun["candidates"] == 0


@pytest.mark.asyncio
async def test_system_message_same_key_is_idempotent(env: LeaveEnv) -> None:
    """同租同幂等键系统站内信：返回既有消息，不重复建消息/线程/投递/审计。"""

    await _seed_extras(env)
    key = f"system-idem-{uuid4().hex[:12]}"
    async with db_session(tenant_id=env.tenant_a) as session:
        first, first_delivery = await create_system_message_in_session(
            session,
            tenant_id=env.tenant_a,
            receiver_id=env.head_teacher_id,
            subject="幂等测试",
            content="这是一条幂等测试系统通知。",
            idempotency_key=key,
            template_code="APPROVAL_TODO",
        )
        assert first_delivery is not None
        second, second_delivery = await create_system_message_in_session(
            session,
            tenant_id=env.tenant_a,
            receiver_id=env.head_teacher_id,
            subject="幂等测试",
            content="这是一条幂等测试系统通知。",
            idempotency_key=key,
            template_code="APPROVAL_TODO",
        )
        await session.commit()
    assert second.id == first.id
    assert second_delivery is None
    message_rows = await rows(
        "select id from messages where tenant_id = :tid and idempotency_key = :key",
        tid=env.tenant_a,
        key=key,
    )
    assert [row["id"] for row in message_rows] == [first.id]
    audits = [
        row
        for row in await _audits("school.message.sent")
        if row["metadata_json"].get("message_id") == str(first.id)
    ]
    assert len(audits) == 1