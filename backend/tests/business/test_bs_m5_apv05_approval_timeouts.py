"""M5 BS-APV-05 业务场景：请假审批的抄送、24h/48h 超时催办升级与系统通知全链路。

Given 学校 A 已分班学生、班主任、抄送人与超管，学生提交请假审批单；
When 24h worker 催办 → 班主任设置抄送 → 48h worker 升级超管 → 班主任通过；
Then 各节点系统站内信（线程/投递/outbox/审计）、approval_requests/steps 时间戳、
approval_cc_recipients、请假状态与详情抄送列表全部符合预期；驳回链路同样通知提交人与抄送人。
"""

import os
from collections.abc import AsyncIterator, Iterator
from uuid import UUID

import pytest

from app.approval.timeout import process_due_approval_timeouts
from tests.integration.test_approval_apv05 import (
    APV_CC,
    APV_SUPER,
    REASON,
    _audits,
    _messages,
    _seed_extras,
    _submit_leave,
    _user_id,
)
from tests.support.db import upgrade_test_database
from tests.support.dsn import assert_test_database_dsn
from tests.support.leave_env import (
    HEAD_TEACHER,
    STUDENT,
    LeaveEnv,
    execute,
    leave_env,
    login,
    make_client,
    rows,
)

pytestmark = [pytest.mark.business]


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


@pytest.mark.asyncio
async def test_bs_m5_apv05_leave_cc_timeout_notifications_end_to_end(env: LeaveEnv) -> None:
    await _seed_extras(env)
    cc_user_id = await _user_id(APV_CC)
    super_id = await _user_id(APV_SUPER)
    await execute(
        "update users set display_name = '抄送人甲' where id = :uid", uid=cc_user_id
    )
    async with make_client() as client:
        student = await login(client, STUDENT)
        head = await login(client, HEAD_TEACHER)
        cc_user = await login(client, APV_CC)
        super_user = await login(client, APV_SUPER)

        # 提交：审批人收到 APPROVAL_TODO；请假单与审批单都是 PENDING
        request_id = await _submit_leave(client, student, env, "bs-approve")
        leave_rows = await rows(
            "select id, status from leave_requests where id = ("
            " select leave_request_id from approval_requests where id = :rid)",
            rid=request_id,
        )
        leave_id = leave_rows[0]["id"]
        assert leave_rows[0]["status"] == "PENDING"
        assert len(await _messages(template_code="APPROVAL_TODO", receiver_id=env.head_teacher_id)) == 1
        todo = (await _messages(template_code="APPROVAL_TODO", receiver_id=env.head_teacher_id))[0]
        assert todo["sender_id"] is None and todo["created_by"] is None
        assert len(
            await rows(
                "select event_type from outbox_events "
                "where payload_json->>'message_id' = :mid",
                mid=str(todo["id"]),
            )
        ) == 1

        # 24h → 催办审批人
        await execute(
            "update approval_requests set created_at = now() - interval '25 hours' "
            "where id = :rid",
            rid=request_id,
        )
        remind_run = await process_due_approval_timeouts(tenant_ids=[env.tenant_a])
        assert remind_run == {
            "tenants": 1,
            "candidates": 1,
            "reminded": 1,
            "escalated": 0,
            "skipped": 0,
            "failed": 0,
        }
        reminder = await _messages(
            template_code="APPROVAL_TIMEOUT_REMINDER", receiver_id=env.head_teacher_id
        )
        assert len(reminder) == 1
        assert "bs-approve" not in reminder[0]["content"]
        assert "张三" not in reminder[0]["content"]
        deliveries = await rows(
            "select channel, status from message_deliveries where message_id = :mid",
            mid=reminder[0]["id"],
        )
        assert len(deliveries) == 1 and deliveries[0]["channel"] == "EMAIL"
        remind_step = (
            await rows(
                "select reminded_at, escalated_at from approval_steps where request_id = :rid",
                rid=request_id,
            )
        )[0]
        assert remind_step["reminded_at"] is not None
        assert remind_step["escalated_at"] is None

        # 审批人设置抄送 → 抄送人收到 APPROVAL_CC_ADDED
        candidates = await client.get(
            f"/api/v1/school/approvals/{request_id}/cc-candidates",
            headers=head,
            params={"q": "抄送人甲"},
        )
        assert candidates.status_code == 200, candidates.text
        assert candidates.json() == {
            "items": [{"id": str(cc_user_id), "display_name": "抄送人甲"}],
            "has_more": False,
        }
        before_cc_detail = await client.get(
            f"/api/v1/school/approvals/{request_id}", headers=head
        )
        assert before_cc_detail.status_code == 200
        assert before_cc_detail.json()["can_edit_cc"] is True
        put_cc = await client.put(
            f"/api/v1/school/approvals/{request_id}/cc",
            headers=head,
            json={"user_ids": [str(cc_user_id)]},
        )
        assert put_cc.status_code == 200, put_cc.text
        assert put_cc.json()["recipients"][0]["display_name"] == "抄送人甲"
        cc_before_decision = await client.get(
            f"/api/v1/school/approvals/{request_id}", headers=cc_user
        )
        assert cc_before_decision.status_code == 200
        assert cc_before_decision.json()["can_edit_cc"] is False
        assert cc_before_decision.json()["cc_recipients"][0]["display_name"] == "抄送人甲"
        assert len(
            await _messages(template_code="APPROVAL_CC_ADDED", receiver_id=cc_user_id)
        ) == 1
        cc_list = await client.get(
            "/api/v1/school/approvals/cc", headers=cc_user, params={"type_code": "LEAVE"}
        )
        assert cc_list.status_code == 200
        assert [item["id"] for item in cc_list.json()["items"]] == [request_id]

        # 48h → 升级超管；不重复催办审批人
        await execute(
            "update approval_requests set created_at = now() - interval '49 hours' "
            "where id = :rid",
            rid=request_id,
        )
        escalate_run = await process_due_approval_timeouts(tenant_ids=[env.tenant_a])
        assert escalate_run["escalated"] == 1 and escalate_run["reminded"] == 0
        escalate_msgs = await _messages(
            template_code="APPROVAL_TIMEOUT_ESCALATED", receiver_id=super_id
        )
        assert len(escalate_msgs) == 1
        assert "张三" not in escalate_msgs[0]["content"]
        assert len(
            await _messages(
                template_code="APPROVAL_TIMEOUT_REMINDER", receiver_id=env.head_teacher_id
            )
        ) == 1
        final_step = (
            await rows(
                "select reminded_at, escalated_at from approval_steps where request_id = :rid",
                rid=request_id,
            )
        )[0]
        assert final_step["reminded_at"] is not None
        assert final_step["escalated_at"] is not None
        assert len(await _audits("school.approval.timeout.reminded")) == 1
        assert len(await _audits("school.approval.timeout.escalated")) == 1

        # 审批通过 → 学生收到 APPROVAL_APPROVED，抄送人收到 APPROVAL_CC_DECIDED
        approved = await client.post(
            f"/api/v1/school/approvals/{request_id}/approve",
            headers=head,
            json={"reason": "同意"},
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "APPROVED"
        leave_row = (
            await rows(
                "select status, decided_at from leave_requests where id = :id",
                id=leave_id,
            )
        )[0]
        assert leave_row["status"] == "APPROVED" and leave_row["decided_at"] is not None
        student_msg = await _messages(
            template_code="APPROVAL_APPROVED", receiver_id=env.student_id
        )
        assert len(student_msg) == 1
        assert REASON[:12] not in student_msg[0]["content"]
        assert "张三" not in student_msg[0]["content"]
        cc_decided = await _messages(
            template_code="APPROVAL_CC_DECIDED", receiver_id=cc_user_id
        )
        assert len(cc_decided) == 1
        assert "张三" not in cc_decided[0]["content"]
        cc_deliveries = await rows(
            "select channel from message_deliveries where message_id = :mid",
            mid=cc_decided[0]["id"],
        )
        assert len(cc_deliveries) == 1 and cc_deliveries[0]["channel"] == "EMAIL"
        detail = await client.get(
            f"/api/v1/school/approvals/{request_id}", headers=cc_user
        )
        assert detail.status_code == 200
        assert [r["user_id"] for r in detail.json()["cc_recipients"]] == [str(cc_user_id)]
        assert detail.json()["cc_recipients"][0]["display_name"] == "抄送人甲"
        assert detail.json()["can_edit_cc"] is False
        assert detail.json()["steps"][0]["reminded_at"] is not None
        assert detail.json()["steps"][0]["escalated_at"] is not None
        decided_candidates = await client.get(
            f"/api/v1/school/approvals/{request_id}/cc-candidates", headers=head
        )
        assert decided_candidates.status_code == 409
        assert decided_candidates.json()["detail"]["code"] == "APPROVAL_ALREADY_DECIDED"

        # 第二条：提交 → 抄送 → 驳回，验证 APPROVAL_REJECTED 与抄送人 CC_DECIDED
        rejected_request_id = await _submit_leave(client, student, env, "bs-reject")
        put_cc2 = await client.put(
            f"/api/v1/school/approvals/{rejected_request_id}/cc",
            headers=head,
            json={"user_ids": [str(cc_user_id)]},
        )
        assert put_cc2.status_code == 200, put_cc2.text
        rejected = await client.post(
            f"/api/v1/school/approvals/{rejected_request_id}/reject",
            headers=head,
            json={"reason": "材料不足，请补充证明"},
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["status"] == "REJECTED"
        assert len(
            await _messages(template_code="APPROVAL_REJECTED", receiver_id=env.student_id)
        ) == 1
        cc_decided_all = await _messages(
            template_code="APPROVAL_CC_DECIDED", receiver_id=cc_user_id
        )
        assert len(cc_decided_all) == 2
        cc_list_done = await client.get(
            "/api/v1/school/approvals/cc",
            headers=cc_user,
            params={"type_code": "LEAVE", "status": "REJECTED"},
        )
        assert [item["id"] for item in cc_list_done.json()["items"]] == [
            rejected_request_id
        ]
        rejected_leave_id = (
            await rows(
                "select leave_request_id from approval_requests where id = :rid",
                rid=rejected_request_id,
            )
        )[0]["leave_request_id"]
        rejected_leave = (
            await rows(
                "select status from leave_requests where id = :id",
                id=UUID(str(rejected_leave_id)),
            )
        )[0]
        assert rejected_leave["status"] == "REJECTED"

        # 超时配置：超管修改 LEAVE 阈值 → GET 反映新值、库内生效、审计留痕
        config_put = await client.put(
            "/api/v1/school/approval-types/LEAVE",
            headers=super_user,
            json={
                "remind_after_hours": 30,
                "escalate_after_hours": 60,
                "reason": "业务场景验证配置阈值",
            },
        )
        assert config_put.status_code == 200, config_put.text
        assert config_put.json()["remind_after_hours"] == 30
        assert config_put.json()["escalate_after_hours"] == 60
        configs = await client.get("/api/v1/school/approval-types", headers=super_user)
        assert configs.status_code == 200
        leave_config = next(item for item in configs.json() if item["code"] == "LEAVE")
        assert leave_config["remind_after_hours"] == 30
        assert leave_config["escalate_after_hours"] == 60
        stored_config = (
            await rows(
                "select remind_after_hours, escalate_after_hours from approval_types "
                "where code = 'LEAVE' and tenant_id = :tid",
                tid=env.tenant_a,
            )
        )[0]
        assert stored_config["remind_after_hours"] == 30
        assert stored_config["escalate_after_hours"] == 60
        config_audits = await _audits("school.approval.type.updated")
        assert len(config_audits) == 1
        assert config_audits[0]["metadata_json"]["reason"] == "业务场景验证配置阈值"