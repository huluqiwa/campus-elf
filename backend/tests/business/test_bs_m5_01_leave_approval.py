"""M5 BS-M5-01 业务场景：学生请假申请到班主任审批的完整链路。

Given 学校 A 已分班学生、班主任与另一所学校 B；
When 学生建草稿→补全→提交→班主任审批中心看到待办→通过（或驳回）→学生查看；
Then 请假单状态、审批单/步骤/动作、状态历史、审计、写操作副作用全部符合预期，
且租户 B 与无关教师全程不可见/不可操作。
"""

import os
from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import UUID

import pytest

from tests.support.db import upgrade_test_database
from tests.support.dsn import assert_test_database_dsn
from tests.support.leave_env import (
    B_TEACHER,
    COUNSELOR,
    HEAD_TEACHER,
    OTHER_TEACHER,
    SCHOOL_B,
    STUDENT,
    LeaveEnv,
    leave_env,
    login,
    make_client,
    rows,
)

pytestmark = [pytest.mark.business]

REASON = (
    "因家中老人住院需要陪同照护，特此申请请假两天，请老师批准。"
    "本人会妥善安排课程进度，返校后及时补交作业并补上落下的内容。"
)
START = "2026-12-21"
END = "2026-12-22"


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


async def _leave_row(leave_id: str) -> Any:
    found = await rows(
        "select status, reason, days, approver_id, submitted_at, decided_at, "
        "student_name, student_no, class_name from leave_requests where id = :id",
        id=UUID(leave_id),
    )
    assert len(found) == 1
    return found[0]


@pytest.mark.asyncio
async def test_student_submit_and_head_teacher_approve_end_to_end(env: LeaveEnv) -> None:
    async with make_client() as client:
        student = await login(client, STUDENT)
        head_teacher = await login(client, HEAD_TEACHER)
        unrelated_teacher = await login(client, OTHER_TEACHER)
        b_teacher = await login(client, B_TEACHER, SCHOOL_B)

        # 草稿可以只填一部分；快照由服务端根据档案生成
        draft_response = await client.post(
            "/api/v1/campus/leaves",
            headers={**student, "Idempotency-Key": "bs5-draft-0001"},
            json={"reason": "先写个草稿"},
        )
        assert draft_response.status_code == 201
        draft = draft_response.json()
        leave_id = draft["id"]
        assert draft["status"] == "DRAFT"
        assert draft["student_name"] == "张三"
        assert draft["class_name"] == "高一(1)班"

        # 学生补全并提交
        patch_response = await client.patch(
            f"/api/v1/campus/leaves/{leave_id}",
            headers=student,
            json={
                "approver_id": str(env.head_teacher_id),
                "reason": REASON,
                "days": 2,
                "start_date": START,
                "end_date": END,
            },
        )
        assert patch_response.status_code == 200
        submit_response = await client.post(
            f"/api/v1/campus/leaves/{leave_id}/submit",
            headers={**student, "Idempotency-Key": "bs5-submit-0001"},
        )
        assert submit_response.status_code == 200
        submitted = submit_response.json()
        assert submitted["status"] == "PENDING"
        approval_id = submitted["approval_request_id"]
        assert approval_id is not None
        assert (await _leave_row(leave_id))["status"] == "PENDING"

        # 指定班主任在审批中心看到待办；无关教师与租户 B 看不到
        todo = await client.get("/api/v1/school/approvals/todo", headers=head_teacher)
        assert todo.status_code == 200
        todo_items = todo.json()["items"]
        assert [item["id"] for item in todo_items if item["id"] == approval_id] == [approval_id]
        item = next(item for item in todo_items if item["id"] == approval_id)
        assert item["type_code"] == "LEAVE"
        assert item["leave_request_id"] == leave_id
        assert item["payload"]["reason"] == REASON
        assert item["payload"]["student_no"] == "S2026001"
        for headers in (unrelated_teacher, b_teacher):
            other_todo = await client.get("/api/v1/school/approvals/todo", headers=headers)
            assert all(row["id"] != approval_id for row in other_todo.json()["items"])
            assert (
                await client.get(
                    f"/api/v1/school/approvals/{approval_id}", headers=headers
                )
            ).status_code == 404

        # 班主任通过
        approve_response = await client.post(
            f"/api/v1/school/approvals/{approval_id}/approve",
            headers={**head_teacher, "Idempotency-Key": "bs5-approve-0001"},
            json={"reason": "情况属实，同意请假"},
        )
        assert approve_response.status_code == 200
        assert approve_response.json()["status"] == "APPROVED"

        # 学生看到最终结果；数据库状态、历史、动作、审计齐全
        detail = await client.get(f"/api/v1/campus/leaves/{leave_id}", headers=student)
        assert detail.status_code == 200
        body = detail.json()
        assert body["status"] == "APPROVED"
        assert body["approval_result"] == "approve"
        assert body["decision_reason"] == "情况属实，同意请假"
        assert body["approver_id"] == str(env.head_teacher_id)

        leave_row = await _leave_row(leave_id)
        assert leave_row["status"] == "APPROVED"
        assert leave_row["submitted_at"] is not None
        assert leave_row["decided_at"] is not None
        history = await rows(
            "select from_status, to_status, actor_id from leave_status_history "
            "where leave_id = :id order by created_at asc",
            id=UUID(leave_id),
        )
        assert [(h["from_status"], h["to_status"]) for h in history] == [
            (None, "DRAFT"),
            ("DRAFT", "PENDING"),
            ("PENDING", "APPROVED"),
        ]
        assert history[-1]["actor_id"] == env.head_teacher_id
        actions = await rows(
            "select action, actor_id from approval_actions where request_id = :id "
            "order by created_at asc",
            id=UUID(approval_id),
        )
        assert [(a["action"], a["actor_id"]) for a in actions] == [
            ("submit", env.student_id),
            ("approve", env.head_teacher_id),
        ]
        audit_actions = [
            row["action"]
            for row in await rows(
                "select action from audit_logs where resource_id = :rid order by sequence",
                rid=leave_id,
            )
        ]
        assert audit_actions == [
            "campus.leave.draft.created",
            "campus.leave.draft.updated",
            "campus.leave.submitted",
            "campus.leave.approved",
        ]

        # 审批后对学生只读：编辑/删除/撤回/再次提交均被拒绝
        for method, path, payload in (
            ("PATCH", f"/api/v1/campus/leaves/{leave_id}", {"days": 1}),
            ("DELETE", f"/api/v1/campus/leaves/{leave_id}", None),
            ("POST", f"/api/v1/campus/leaves/{leave_id}/withdraw", None),
        ):
            response = await client.request(method, path, headers=student, json=payload)
            assert response.status_code == 409
        assert (await _leave_row(leave_id))["status"] == "APPROVED"


@pytest.mark.asyncio
async def test_student_submit_counselor_reject_withdraw_path(env: LeaveEnv) -> None:
    async with make_client() as client:
        student = await login(client, STUDENT)
        counselor = await login(client, COUNSELOR)

        # 驳回：理由必填并原样回显给学生
        draft = (
            await client.post(
                "/api/v1/campus/leaves",
                headers={**student, "Idempotency-Key": "bs5-reject-draft"},
                json={
                    "approver_id": str(env.counselor_id),
                    "reason": REASON,
                    "days": 1,
                    "start_date": START,
                    "end_date": START,
                },
            )
        ).json()
        submitted = (
            await client.post(
                f"/api/v1/campus/leaves/{draft['id']}/submit",
                headers={**student, "Idempotency-Key": "bs5-reject-submit"},
            )
        ).json()
        approval_id = submitted["approval_request_id"]
        reason = "请假事由缺少具体行程，请补充后重新申请"
        rejected = await client.post(
            f"/api/v1/school/approvals/{approval_id}/reject",
            headers=counselor,
            json={"reason": reason},
        )
        assert rejected.status_code == 200
        assert rejected.json()["status"] == "REJECTED"
        body = (await client.get(f"/api/v1/campus/leaves/{draft['id']}", headers=student)).json()
        assert body["status"] == "REJECTED"
        assert body["approval_result"] == "reject"
        assert body["decision_reason"] == reason

        # 撤回：另一张待审批单可由学生撤回，审批单变 CANCELLED 且不能继续审批
        draft2 = (
            await client.post(
                "/api/v1/campus/leaves",
                headers={**student, "Idempotency-Key": "bs5-withdraw-draft"},
                json={
                    "approver_id": str(env.counselor_id),
                    "reason": REASON,
                    "days": 2,
                    "start_date": START,
                    "end_date": END,
                },
            )
        ).json()
        submitted2 = (
            await client.post(
                f"/api/v1/campus/leaves/{draft2['id']}/submit",
                headers={**student, "Idempotency-Key": "bs5-withdraw-" + "submit"},
            )
        ).json()
        approval_id2 = submitted2["approval_request_id"]
        withdrawn = await client.post(
            f"/api/v1/campus/leaves/{draft2['id']}/withdraw", headers=student
        )
        assert withdrawn.status_code == 200
        assert withdrawn.json()["status"] == "WITHDRAWN"
        assert (
            await rows("select status from approval_requests where id = :id", id=UUID(approval_id2))
        )[0]["status"] == "CANCELLED"
        late_approve = await client.post(
            f"/api/v1/school/approvals/{approval_id2}/approve",
            headers=counselor,
            json={"reason": "同意"},
        )
        assert late_approve.status_code == 409
        assert (await _leave_row(draft2["id"]))["status"] == "WITHDRAWN"