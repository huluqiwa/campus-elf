"""M5 LEAVE-01/02 + APV-03 集成测试（真实 PG + 租户 RLS 应用角色）。

覆盖：
- 草稿创建/幂等重放/同键异载荷 409/部分编辑/物理删除/他人与跨租 404；
- 提交完整校验（缘由/日期/天数/班级/档案/审批人二选一）、幂等提交、审批单+步骤+动作+历史+审计；
- 审批中心按类型分发：LEAVE 仅目标审批人可见/可批、权限码缺失 403 审计、驳回理由必填、通过/驳回状态与只读；
- 撤回与撤回后审批 409；B 端 cancel 命中 LEAVE 409；并发双审批仅一个赢家；
- RLS 跨租直查不可见。
"""

import asyncio
import os
from collections.abc import AsyncIterator, Iterator
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.db.session import db_session
from tests.support.auth import login_platform
from tests.support.db import make_test_engine, upgrade_test_database
from tests.support.dsn import assert_test_database_dsn
from tests.support.leave_env import (
    B_STUDENT,
    B_TEACHER,
    COUNSELOR,
    HEAD_TEACHER,
    KB_UPLOADER,
    NO_PERM_APPROVER,
    OTHER_TEACHER,
    PASSWORD,
    PLATFORM_OPERATOR,
    SCHOOL_B,
    STUDENT,
    STUDENT_CLASS2,
    STUDENT_NOPERM,
    STUDENT_NOPROFILE,
    STUDENT_OTHER,
    STUDENT_UNASSIGNED,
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


def _valid_payload(env: LeaveEnv, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "approver_id": str(env.head_teacher_id),
        "reason": REASON,
        "days": DAYS,
        "start_date": START,
        "end_date": END,
    }
    payload.update(overrides)
    return payload


async def _create_draft(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    key: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/campus/leaves",
        headers={**headers, "Idempotency-Key": key},
        json=payload or {},
    )
    assert response.status_code == 201, response.text
    return cast(dict[str, Any], response.json())


async def _submit(
    client: AsyncClient,
    headers: dict[str, str],
    leave_id: str,
    *,
    key: str,
) -> dict[str, Any]:
    response = await client.post(
        f"/api/v1/campus/leaves/{leave_id}/submit",
        headers={**headers, "Idempotency-Key": key},
    )
    assert response.status_code == 200, response.text
    return cast(dict[str, Any], response.json())


async def _audit_rows(action: str) -> list[Any]:
    return await rows(
        "select action, result, resource_id, actor_id, metadata_json "
        "from audit_logs where action = :action order by sequence asc",
        action=action,
    )


@pytest.mark.asyncio
async def test_draft_crud_idempotency_and_validation(env: LeaveEnv) -> None:
    async with make_client() as client:
        headers = await login(client, STUDENT)
        bad_headers = await login(client, STUDENT_NOPERM)
        other_headers = await login(client, STUDENT_OTHER)
        b_headers = await login(client, B_STUDENT, SCHOOL_B)

        forbidden = await client.post(
            "/api/v1/campus/leaves",
            headers={**bad_headers, "Idempotency-Key": "noperm-key-001"},
            json={},
        )
        assert forbidden.status_code == 403
        denied_rows = await _audit_rows("auth.permission.denied")
        assert any(
            row["resource_id"] == "campus.leave.create" and row["result"] == "failure"
            for row in denied_rows
        )

        missing_key = await client.post("/api/v1/campus/leaves", headers=headers, json={})
        assert missing_key.status_code == 422
        assert missing_key.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"

        created = await _create_draft(
            client, headers, key="draft-key-0001", payload={"reason": "短缘由"}
        )
        leave_id = created["id"]
        assert created["status"] == "DRAFT"
        assert created["student_name"] == "张三"
        assert created["student_no"] == "S2026001"
        assert created["class_name"] == "高一(1)班"
        assert created["replayed"] is False

        replay = await client.post(
            "/api/v1/campus/leaves",
            headers={**headers, "Idempotency-Key": "draft-key-0001"},
            json={"reason": "短缘由"},
        )
        assert replay.status_code == 200
        assert replay.json()["id"] == leave_id
        assert replay.json()["replayed"] is True
        replay_rows = await rows(
            "select id from leave_requests where create_idempotency_key = :key",
            key="draft-key-0001",
        )
        assert len(replay_rows) == 1

        conflict = await client.post(
            "/api/v1/campus/leaves",
            headers={**headers, "Idempotency-Key": "draft-key-0001"},
            json={"reason": "不同的载荷"},
        )
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"

        forged = await client.patch(
            f"/api/v1/campus/leaves/{leave_id}",
            headers=headers,
            json={"student_name": "伪造姓名"},
        )
        assert forged.status_code == 422

        bad_days = await client.patch(
            f"/api/v1/campus/leaves/{leave_id}",
            headers=headers,
            json={"days": 0},
        )
        assert bad_days.status_code == 422
        assert bad_days.json()["detail"]["code"] == "LEAVE_DAYS_INVALID"
        assert bad_days.json()["detail"]["field"] == "days"

        too_many_days = await client.patch(
            f"/api/v1/campus/leaves/{leave_id}",
            headers=headers,
            json={"days": 367},
        )
        assert too_many_days.status_code == 422
        assert too_many_days.json()["detail"]["code"] == "LEAVE_DAYS_INVALID"
        assert too_many_days.json()["detail"]["field"] == "days"

        bad_range = await client.patch(
            f"/api/v1/campus/leaves/{leave_id}",
            headers=headers,
            json={"start_date": END, "end_date": START},
        )
        assert bad_range.status_code == 422
        assert bad_range.json()["detail"]["code"] == "LEAVE_DATE_RANGE_INVALID"

        updated = await client.patch(
            f"/api/v1/campus/leaves/{leave_id}",
            headers=headers,
            json=_valid_payload(env),
        )
        assert updated.status_code == 200
        body = updated.json()
        assert body["days"] == DAYS
        assert body["class_name"] == "高一(1)班"
        assert body["student_name"] == "张三"
        assert (await _audit_rows("campus.leave.draft.updated"))[0]["resource_id"] == leave_id

        # 非本人/跨租统一 404
        for headers_forbidden in (other_headers, b_headers):
            detail = await client.get(
                f"/api/v1/campus/leaves/{leave_id}", headers=headers_forbidden
            )
            assert detail.status_code == 404
            patch = await client.patch(
                f"/api/v1/campus/leaves/{leave_id}",
                headers=headers_forbidden,
                json={"days": 2},
            )
            assert patch.status_code == 404
            delete = await client.delete(
                f"/api/v1/campus/leaves/{leave_id}", headers=headers_forbidden
            )
            assert delete.status_code == 404
        denied_events = await _audit_rows("campus.leave.access.denied")
        assert any(
            row["resource_id"] == leave_id
            and row["actor_id"] == env.student_other_id
            and row["result"] == "denied"
            and row["metadata_json"]["action"] == "get_detail"
            and row["metadata_json"]["code"] == "LEAVE_NOT_FOUND"
            for row in denied_events
        )
        assert any(
            row["resource_id"] == leave_id
            and row["actor_id"] == env.b_student_id
            and row["metadata_json"]["action"] == "delete_draft"
            for row in denied_events
        )
        # 跨租用户审计只记在其所属租户，不写入租户 A 的审计账本。
        b_denied_tenants = await rows(
            "select tenant_id from audit_logs "
            "where action = 'campus.leave.access.denied' and actor_id = :aid",
            aid=env.b_student_id,
        )
        assert b_denied_tenants and all(
            row["tenant_id"] == env.tenant_b for row in b_denied_tenants
        )

        deleted = await client.delete(f"/api/v1/campus/leaves/{leave_id}", headers=headers)
        assert deleted.status_code == 204
        assert (
            await rows("select id from leave_requests where id = :id", id=UUID(leave_id))
        ) == []
        assert (
            await rows(
                "select id from leave_status_history where leave_id = :id", id=UUID(leave_id)
            )
        ) == []
        deleted_audit = await _audit_rows("campus.leave.draft.deleted")
        assert any(row["resource_id"] == leave_id for row in deleted_audit)
        again = await client.delete(f"/api/v1/campus/leaves/{leave_id}", headers=headers)
        assert again.status_code == 404


@pytest.mark.asyncio
async def test_submit_validation_success_and_snapshot(env: LeaveEnv) -> None:
    async with make_client() as client:
        headers = await login(client, STUDENT)

        draft = await _create_draft(
            client,
            headers,
            key="submit-draft-01",
            payload={"reason": "太短", "days": 2, "start_date": START, "end_date": END},
        )
        leave_id = draft["id"]
        missing = await client.post(f"/api/v1/campus/leaves/{leave_id}/submit", headers=headers)
        assert missing.status_code == 422
        assert missing.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"
        too_short = await client.post(
            f"/api/v1/campus/leaves/{leave_id}/submit",
            headers={**headers, "Idempotency-Key": "submit-key-0001"},
        )
        assert too_short.status_code == 422
        assert too_short.json()["detail"]["code"] == "LEAVE_REASON_TOO_SHORT"
        assert too_short.json()["detail"]["field"] == "reason"

        fixed = await client.patch(
            f"/api/v1/campus/leaves/{leave_id}",
            headers=headers,
            json={"reason": REASON, "days": 2, "approver_id": str(env.head_teacher_id)},
        )
        assert fixed.status_code == 200
        mismatch = await client.post(
            f"/api/v1/campus/leaves/{leave_id}/submit",
            headers={**headers, "Idempotency-Key": "submit-key-0001"},
        )
        assert mismatch.status_code == 422
        assert mismatch.json()["detail"]["code"] == "LEAVE_DAYS_MISMATCH"
        assert mismatch.json()["detail"]["field"] == "days"

        await client.patch(
            f"/api/v1/campus/leaves/{leave_id}", headers=headers, json={"days": DAYS}
        )
        bad_approver = await client.patch(
            f"/api/v1/campus/leaves/{leave_id}",
            headers=headers,
            json={"approver_id": str(env.other_teacher_id)},
        )
        assert bad_approver.status_code == 200
        invalid_approver = await client.post(
            f"/api/v1/campus/leaves/{leave_id}/submit",
            headers={**headers, "Idempotency-Key": "submit-key-0001"},
        )
        assert invalid_approver.status_code == 422
        assert invalid_approver.json()["detail"]["code"] == "LEAVE_APPROVER_INVALID"
        assert invalid_approver.json()["detail"]["field"] == "approver_id"

        await client.patch(
            f"/api/v1/campus/leaves/{leave_id}",
            headers=headers,
            json={"approver_id": str(env.head_teacher_id)},
        )
        submitted = await _submit(client, headers, leave_id, key="submit-key-0001")
        assert submitted["status"] == "PENDING"
        assert submitted["replayed"] is False
        assert submitted["student_name"] == "张三"
        assert submitted["student_no"] == "S2026001"
        assert submitted["class_name"] == "高一(1)班"
        approval_id = submitted["approval_request_id"]
        assert approval_id is not None

        approval_rows = await rows(
            "select r.id, r.status, r.leave_request_id, r.submitter_id, "
            "s.approver_id, s.status as step_status "
            "from approval_requests r join approval_steps s on s.request_id = r.id "
            "where r.id = :id",
            id=UUID(approval_id),
        )
        assert len(approval_rows) == 1
        assert approval_rows[0]["status"] == "PENDING"
        assert approval_rows[0]["leave_request_id"] == UUID(leave_id)
        assert approval_rows[0]["approver_id"] == env.head_teacher_id
        assert approval_rows[0]["step_status"] == "PENDING"
        type_rows = await rows(
            "select t.code from approval_requests r join approval_types t on t.id = r.type_id "
            "where r.id = :id",
            id=UUID(approval_id),
        )
        assert type_rows[0]["code"] == "LEAVE"
        actions = await rows(
            "select action from approval_actions where request_id = :id",
            id=UUID(approval_id),
        )
        assert [row["action"] for row in actions] == ["submit"]
        history = await rows(
            "select from_status, to_status, actor_id from leave_status_history "
            "where leave_id = :id order by created_at asc",
            id=UUID(leave_id),
        )
        assert [(row["from_status"], row["to_status"]) for row in history] == [
            (None, "DRAFT"),
            ("DRAFT", "PENDING"),
        ]
        assert history[-1]["actor_id"] == env.student_id
        submit_audit = await _audit_rows("campus.leave.submitted")
        assert submit_audit and submit_audit[0]["resource_id"] == leave_id
        assert submit_audit[0]["metadata_json"]["approval_request_id"] == approval_id

        replay = await client.post(
            f"/api/v1/campus/leaves/{leave_id}/submit",
            headers={**headers, "Idempotency-Key": "submit-key-0001"},
        )
        assert replay.status_code == 200
        assert replay.json()["replayed"] is True
        assert replay.json()["approval_request_id"] == approval_id
        approval_count = await rows(
            "select id from approval_requests where leave_request_id = :id",
            id=UUID(leave_id),
        )
        assert len(approval_count) == 1

        repeat = await client.post(
            f"/api/v1/campus/leaves/{leave_id}/submit",
            headers={**headers, "Idempotency-Key": "submit-key-0002"},
        )
        assert repeat.status_code == 409
        assert repeat.json()["detail"]["code"] == "LEAVE_NOT_DRAFT"
        for method, path, body in (
            ("PATCH", f"/api/v1/campus/leaves/{leave_id}", {"days": 1}),
            ("DELETE", f"/api/v1/campus/leaves/{leave_id}", None),
        ):
            response = await client.request(method, path, headers=headers, json=body)
            assert response.status_code == 409

        # 未分班 / 无学生档案：提交时报字段级 422
        unassigned_headers = await login(client, STUDENT_UNASSIGNED)
        unassigned_draft = await _create_draft(
            client,
            unassigned_headers,
            key="unassigned-draft-1",
            payload=_valid_payload(env),
        )
        unassigned_submit = await client.post(
            f"/api/v1/campus/leaves/{unassigned_draft['id']}/submit",
            headers={**unassigned_headers, "Idempotency-Key": "unassigned-submit-1"},
        )
        assert unassigned_submit.status_code == 422
        assert unassigned_submit.json()["detail"]["code"] == "LEAVE_CLASS_NOT_ASSIGNED"
        assert unassigned_submit.json()["detail"]["field"] == "class_id"

        noprofile_headers = await login(client, STUDENT_NOPROFILE)
        noprofile_draft = await _create_draft(
            client,
            noprofile_headers,
            key="noprofile-draft-1",
            payload=_valid_payload(env),
        )
        noprofile_submit = await client.post(
            f"/api/v1/campus/leaves/{noprofile_draft['id']}/submit",
            headers={**noprofile_headers, "Idempotency-Key": "noprofile-submit-1"},
        )
        assert noprofile_submit.status_code == 422
        assert noprofile_submit.json()["detail"]["code"] == "LEAVE_STUDENT_PROFILE_INCOMPLETE"
        assert noprofile_submit.json()["detail"]["field"] == "student_id"


@pytest.mark.asyncio
async def test_submit_allowed_but_approver_without_leave_permission_gets_403(
    env: LeaveEnv,
) -> None:
    async with make_client() as client:
        student_headers = await login(client, STUDENT_CLASS2)
        draft = await _create_draft(
            client,
            student_headers,
            key="noperm-approver-draft",
            payload=_valid_payload(env, approver_id=str(env.no_perm_approver_id)),
        )
        submitted = await _submit(
            client, student_headers, draft["id"], key="noperm-approver-submit"
        )
        assert submitted["status"] == "PENDING"
        approval_id = submitted["approval_request_id"]

        approver_headers = await login(client, NO_PERM_APPROVER)
        todo = await client.get("/api/v1/school/approvals/todo", headers=approver_headers)
        assert todo.status_code == 200
        assert any(item["id"] == approval_id for item in todo.json()["items"])
        approve = await client.post(
            f"/api/v1/school/approvals/{approval_id}/approve",
            headers=approver_headers,
            json={"reason": "同意"},
        )
        assert approve.status_code == 403
        leave_rows = await rows(
            "select status from leave_requests where id = :id", id=UUID(draft["id"])
        )
        assert leave_rows[0]["status"] == "PENDING"
        denied = await _audit_rows("auth.permission.denied")
        assert any(
            row["resource_id"] == "school.kb.approval|school.approval.leave"
            and row["metadata_json"]["reason"] == "missing_permission"
            for row in denied
        )
        assert leave_rows[0]["status"] == "PENDING"


@pytest.mark.asyncio
async def test_approval_visibility_reject_approve_and_readonly(env: LeaveEnv) -> None:
    async with make_client() as client:
        student_headers = await login(client, STUDENT)
        head_headers = await login(client, HEAD_TEACHER)
        other_headers = await login(client, OTHER_TEACHER)
        counselor_headers = await login(client, COUNSELOR)
        b_teacher_headers = await login(client, B_TEACHER, SCHOOL_B)
        b_student_headers = await login(client, B_STUDENT, SCHOOL_B)

        draft = await _create_draft(
            client, student_headers, key="approval-draft-1", payload=_valid_payload(env)
        )
        submitted = await _submit(
            client, student_headers, draft["id"], key="approval-submit-1"
        )
        approval_id = submitted["approval_request_id"]

        head_todo = await client.get("/api/v1/school/approvals/todo", headers=head_headers)
        assert head_todo.status_code == 200
        assert any(
            item["id"] == approval_id and item["leave_request_id"] == draft["id"]
            for item in head_todo.json()["items"]
        )
        other_todo = await client.get("/api/v1/school/approvals/todo", headers=other_headers)
        assert all(item["id"] != approval_id for item in other_todo.json()["items"])
        head_detail = await client.get(
            f"/api/v1/school/approvals/{approval_id}", headers=head_headers
        )
        assert head_detail.status_code == 200
        detail_body = head_detail.json()
        assert detail_body["steps"][0]["approver_id"] == str(env.head_teacher_id)
        assert detail_body["request"]["leave_request_id"] == draft["id"]
        assert (
            await client.get(
                f"/api/v1/school/approvals/{approval_id}", headers=other_headers
            )
        ).status_code == 404
        assert (
            await client.get(
                f"/api/v1/school/approvals/{approval_id}", headers=b_teacher_headers
            )
        ).status_code == 404
        not_assigned = await client.post(
            f"/api/v1/school/approvals/{approval_id}/approve",
            headers=other_headers,
            json={"reason": "同意"},
        )
        assert not_assigned.status_code == 403
        assert not_assigned.json()["detail"]["code"] == "APPROVAL_ACTOR_NOT_ASSIGNED"
        leave_denied = await _audit_rows("school.leave.approval.denied")
        assert any(
            row["result"] == "denied"
            and row["resource_id"] == approval_id
            and row["metadata_json"]["code"] == "APPROVAL_ACTOR_NOT_ASSIGNED"
            for row in leave_denied
        )

        reject_without_reason = await client.post(
            f"/api/v1/school/approvals/{approval_id}/reject",
            headers=head_headers,
            json={},
        )
        assert reject_without_reason.status_code == 422
        assert reject_without_reason.json()["detail"]["code"] == "REJECT_REASON_REQUIRED"
        reject_blank = await client.post(
            f"/api/v1/school/approvals/{approval_id}/reject",
            headers=head_headers,
            json={"reason": "   "},
        )
        assert reject_blank.status_code == 422
        assert (
            await rows("select status from leave_requests where id = :id", id=UUID(draft["id"]))
        )[0]["status"] == "PENDING"

        reject_reason = "材料不完整，请补充证明"
        rejected = await client.post(
            f"/api/v1/school/approvals/{approval_id}/reject",
            headers=head_headers,
            json={"reason": reject_reason},
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["status"] == "REJECTED"
        assert rejected.json()["result"] == "reject"
        assert rejected.json()["reject_reason"] == reject_reason

        leave_rows = await rows(
            "select status, decided_at, submitted_at from leave_requests where id = :id",
            id=UUID(draft["id"]),
        )
        assert leave_rows[0]["status"] == "REJECTED"
        assert leave_rows[0]["decided_at"] is not None
        history = await rows(
            "select from_status, to_status, actor_id, reason from leave_status_history "
            "where leave_id = :id order by created_at asc",
            id=UUID(draft["id"]),
        )
        assert history[-1]["from_status"] == "PENDING"
        assert history[-1]["to_status"] == "REJECTED"
        assert history[-1]["actor_id"] == env.head_teacher_id
        assert history[-1]["reason"] == reject_reason
        step_rows = await rows(
            "select status, acted_by, comment from approval_steps where request_id = :id",
            id=UUID(approval_id),
        )
        assert step_rows[0]["status"] == "REJECTED"
        assert step_rows[0]["acted_by"] == env.head_teacher_id
        assert step_rows[0]["comment"] == reject_reason
        actions = await rows(
            "select action, actor_id, reason from approval_actions "
            "where request_id = :id order by created_at asc",
            id=UUID(approval_id),
        )
        assert actions[-1]["action"] == "reject"
        assert actions[-1]["reason"] == reject_reason
        rejected_audits = await _audit_rows("campus.leave.rejected")
        assert any(
            row["resource_id"] == draft["id"] and row["actor_id"] == env.head_teacher_id
            for row in rejected_audits
        )

        student_detail = await client.get(
            f"/api/v1/campus/leaves/{draft['id']}", headers=student_headers
        )
        assert student_detail.status_code == 200
        student_body = student_detail.json()
        assert student_body["status"] == "REJECTED"
        assert student_body["approval_result"] == "reject"
        assert student_body["decision_reason"] == reject_reason
        assert student_body["approver_id"] == str(env.head_teacher_id)
        assert student_body["decided_at"] is not None
        for method, path, payload in (
            ("PATCH", f"/api/v1/campus/leaves/{draft['id']}", {"days": 1}),
            ("DELETE", f"/api/v1/campus/leaves/{draft['id']}", None),
            ("POST", f"/api/v1/campus/leaves/{draft['id']}/withdraw", None),
        ):
            response = await client.request(
                method, path, headers=student_headers, json=payload
            )
            assert response.status_code == 409
        resubmit = await client.post(
            f"/api/v1/campus/leaves/{draft['id']}/submit",
            headers={**student_headers, "Idempotency-Key": "approval-submit-2"},
        )
        assert resubmit.status_code == 409

        # 通过路径：指定辅导员审批；同键同载荷重放不产生第二个动作
        draft2 = await _create_draft(
            client,
            student_headers,
            key="approval-draft-2",
            payload=_valid_payload(
                env, approver_id=str(env.counselor_id), days=1,
                start_date=START, end_date=START,
            ),
        )
        submitted2 = await _submit(
            client, student_headers, draft2["id"], key="approval-submit-3"
        )
        approval_id2 = submitted2["approval_request_id"]
        approve_reason = "情况属实，同意请假"
        approved = await client.post(
            f"/api/v1/school/approvals/{approval_id2}/approve",
            headers={**counselor_headers, "Idempotency-Key": "approve-key-0001"},
            json={"reason": approve_reason},
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "APPROVED"
        assert approved.json()["result"] == "approve"
        replay_approve = await client.post(
            f"/api/v1/school/approvals/{approval_id2}/approve",
            headers={**counselor_headers, "Idempotency-Key": "approve-key-0001"},
            json={"reason": approve_reason},
        )
        assert replay_approve.status_code == 200
        assert replay_approve.json()["id"] == approval_id2
        approve_actions = await rows(
            "select action from approval_actions where request_id = :id and action = 'approve'",
            id=UUID(approval_id2),
        )
        assert len(approve_actions) == 1
        conflict_key = await client.post(
            f"/api/v1/school/approvals/{approval_id2}/approve",
            headers={**counselor_headers, "Idempotency-Key": "approve-key-0001"},
            json={"reason": "换了理由"},
        )
        assert conflict_key.status_code == 409
        assert conflict_key.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"
        second_approve = await client.post(
            f"/api/v1/school/approvals/{approval_id2}/approve",
            headers={**counselor_headers, "Idempotency-Key": "approve-key-0002"},
            json={"reason": approve_reason},
        )
        assert second_approve.status_code == 409

        approved_leave = await rows(
            "select status, decided_at from leave_requests where id = :id",
            id=UUID(draft2["id"]),
        )
        assert approved_leave[0]["status"] == "APPROVED"
        assert approved_leave[0]["decided_at"] is not None
        approved_detail = await client.get(
            f"/api/v1/campus/leaves/{draft2['id']}", headers=student_headers
        )
        assert approved_detail.json()["status"] == "APPROVED"
        assert approved_detail.json()["approval_result"] == "approve"
        assert approved_detail.json()["decision_reason"] == approve_reason
        approved_audit = await _audit_rows("campus.leave.approved")
        assert any(row["resource_id"] == draft2["id"] for row in approved_audit)

        other_student_view = await client.get(
            f"/api/v1/campus/leaves/{draft2['id']}", headers=(await login(client, STUDENT_OTHER))
        )
        assert other_student_view.status_code == 404
        b_student_view = await client.get(
            f"/api/v1/campus/leaves/{draft2['id']}", headers=b_student_headers
        )
        assert b_student_view.status_code == 404

        # done 收口：仅审批人自己动作往来单可见；无关教师看不到
        counselor_done = await client.get("/api/v1/school/approvals/done", headers=counselor_headers)
        assert counselor_done.status_code == 200
        assert any(item["id"] == approval_id2 for item in counselor_done.json()["items"])
        other_done = await client.get("/api/v1/school/approvals/done", headers=other_headers)
        assert all(
            item["id"] not in (approval_id, approval_id2)
            for item in other_done.json()["items"]
        )
        head_done = await client.get("/api/v1/school/approvals/done", headers=head_headers)
        assert any(item["id"] == approval_id for item in head_done.json()["items"])
        assert all(item["id"] != approval_id2 for item in head_done.json()["items"])


@pytest.mark.asyncio
async def test_withdraw_cancel_endpoint_and_concurrent_approve(env: LeaveEnv) -> None:
    async with make_client() as client:
        student_headers = await login(client, STUDENT)
        other_headers = await login(client, STUDENT_OTHER)
        head_headers = await login(client, HEAD_TEACHER)
        uploader_headers = await login(client, KB_UPLOADER)

        draft = await _create_draft(
            client, student_headers, key="withdraw-draft-1", payload=_valid_payload(env)
        )
        submitted = await _submit(
            client, student_headers, draft["id"], key="withdraw-submit-1"
        )
        approval_id = submitted["approval_request_id"]

        b_cancel = await client.post(
            f"/api/v1/school/approvals/{approval_id}/cancel", headers=uploader_headers
        )
        assert b_cancel.status_code == 409
        assert b_cancel.json()["detail"]["code"] == "APPROVAL_TYPE_UNSUPPORTED"
        cancel_denied = await _audit_rows("school.leave.approval.denied")
        assert any(
            row["resource_id"] == approval_id
            and row["actor_id"] == env.kb_uploader_id
            and row["metadata_json"]["action"] == "cancel"
            and row["metadata_json"]["code"] == "APPROVAL_TYPE_UNSUPPORTED"
            for row in cancel_denied
        )

        assert (
            await client.post(
                f"/api/v1/campus/leaves/{draft['id']}/withdraw", headers=other_headers
            )
        ).status_code == 404
        withdrawn = await client.post(
            f"/api/v1/campus/leaves/{draft['id']}/withdraw", headers=student_headers
        )
        assert withdrawn.status_code == 200, withdrawn.text
        assert withdrawn.json()["status"] == "WITHDRAWN"
        request_row = await rows(
            "select status, result from approval_requests where id = :id",
            id=UUID(approval_id),
        )
        assert request_row[0]["status"] == "CANCELLED"
        assert request_row[0]["result"] == "cancel"
        history = await rows(
            "select from_status, to_status, actor_id from leave_status_history "
            "where leave_id = :id order by created_at asc",
            id=UUID(draft["id"]),
        )
        assert history[-1]["to_status"] == "WITHDRAWN"
        assert history[-1]["actor_id"] == env.student_id
        assert any(
            row["resource_id"] == draft["id"]
            for row in await _audit_rows("campus.leave.withdrawn")
        )

        approve_after = await client.post(
            f"/api/v1/school/approvals/{approval_id}/approve",
            headers=head_headers,
            json={"reason": "同意"},
        )
        assert approve_after.status_code == 409
        again = await client.post(
            f"/api/v1/campus/leaves/{draft['id']}/withdraw", headers=student_headers
        )
        assert again.status_code == 409
        todo = await client.get("/api/v1/school/approvals/todo", headers=head_headers)
        assert all(item["id"] != approval_id for item in todo.json()["items"])

        # 并发双审批：只允许一个赢家，另一个 409，动作只有一条
        draft2 = await _create_draft(
            client, student_headers, key="race-draft-0001", payload=_valid_payload(env)
        )
        submitted2 = await _submit(
            client, student_headers, draft2["id"], key="race-submit-0001"
        )
        approval_id2 = submitted2["approval_request_id"]

        async def _approve(key: str) -> int:
            response = await client.post(
                f"/api/v1/school/approvals/{approval_id2}/approve",
                headers={**head_headers, "Idempotency-Key": key},
                json={"reason": "同意请假"},
            )
            return response.status_code

        statuses = sorted(
            await asyncio.gather(
                _approve("race-approve-0001"), _approve("race-approve-0002")
            )
        )
        assert statuses == [200, 409]
        approve_actions = await rows(
            "select id from approval_actions where request_id = :id and action = 'approve'",
            id=UUID(approval_id2),
        )
        assert len(approve_actions) == 1
        final_rows = await rows(
            "select r.status as request_status, l.status as leave_status "
            "from approval_requests r join leave_requests l on l.id = r.leave_request_id "
            "where r.id = :id",
            id=UUID(approval_id2),
        )
        assert final_rows[0]["request_status"] == "APPROVED"
        assert final_rows[0]["leave_status"] == "APPROVED"


@pytest.mark.asyncio
async def test_rls_hides_leave_rows_across_tenants(env: LeaveEnv) -> None:
    async with make_client() as client:
        student_headers = await login(client, STUDENT)
        draft = await _create_draft(
            client, student_headers, key="rls-draft-0001", payload=_valid_payload(env)
        )
    async with db_session(tenant_id=env.tenant_b) as session:
        result = await session.execute(
            text("select count(*) from leave_requests where id = :leave_id"),
            {"leave_id": UUID(draft["id"])},
        )
        assert result.scalar_one() == 0


@pytest.mark.asyncio
async def test_unique_pending_approval_constraint(env: LeaveEnv) -> None:
    """同一请假单最多一个 PENDING 审批单（部分唯一索引兜底）。"""

    async with make_client() as client:
        student_headers = await login(client, STUDENT)
        draft = await _create_draft(
            client, student_headers, key="unique-pending-draft", payload=_valid_payload(env)
        )
        submitted = await _submit(
            client, student_headers, draft["id"], key="unique-pending-submit"
        )
        assert submitted["approval_request_id"] is not None
        engine = make_test_engine("admin")
        try:
            async with engine.connect() as conn:
                request_row = (
                    await conn.execute(
                        text(
                            "select id, tenant_id, type_id, submitter_id, title "
                            "from approval_requests where id = :id"
                        ),
                        {"id": UUID(submitted["approval_request_id"])},
                    )
                ).mappings().one()
            with pytest.raises(IntegrityError):
                async with engine.begin() as conn:
                    await conn.execute(
                        text(
                            "insert into approval_requests "
                            "(tenant_id, type_id, leave_request_id, submitter_id, status, "
                            "current_step, title) values (:tid, :type_id, :leave_id, "
                            ":submitter_id, 'PENDING', 1, :title)"
                        ),
                        {
                            "tid": request_row["tenant_id"],
                            "type_id": request_row["type_id"],
                            "leave_id": UUID(draft["id"]),
                            "submitter_id": request_row["submitter_id"],
                            "title": "重复待审批单",
                        },
                    )
        finally:
            await engine.dispose()


@pytest.mark.asyncio
async def test_approval_entry_gate_blocks_probing_for_no_permission_actors(
    env: LeaveEnv,
) -> None:
    async with make_client() as client:
        student_headers = await login(client, STUDENT)
        uploader_headers = await login(client, KB_UPLOADER)
        todo_only_headers = await login(client, NO_PERM_APPROVER)
        platform_headers = await login_platform(client, PLATFORM_OPERATOR, password=PASSWORD)

        draft = await _create_draft(
            client, student_headers, key="gate-draft-0001", payload=_valid_payload(env)
        )
        submitted = await _submit(client, student_headers, draft["id"], key="gate-submit-0001")
        existing_id = submitted["approval_request_id"]
        missing_id = str(uuid4())

        for headers in (student_headers, uploader_headers, todo_only_headers, platform_headers):
            for action in ("approve", "reject"):
                for approval_id in (existing_id, missing_id):
                    response = await client.post(
                        f"/api/v1/school/approvals/{approval_id}/{action}",
                        headers=headers,
                        json={"reason": "测试"},
                    )
                    assert response.status_code == 403, (
                        headers,
                        action,
                        approval_id,
                        response.text,
                    )

        platform_denied = await rows(
            "select actor_realm, resource_id, metadata_json from audit_logs "
            "where action = 'auth.permission.denied' and actor_realm = 'platform'"
        )
        assert platform_denied
        assert any(
            row["resource_id"] == "school.kb.approval|school.approval.leave"
            and row["metadata_json"]["reason"] == "realm_mismatch"
            for row in platform_denied
        )
        tenant_denied = await rows(
            "select resource_id, metadata_json from audit_logs "
            "where action = 'auth.permission.denied' and actor_id = :aid",
            aid=env.kb_uploader_id,
        )
        assert tenant_denied
        assert all(
            row["resource_id"] == "school.kb.approval|school.approval.leave"
            and row["metadata_json"]["reason"] == "missing_permission"
            for row in tenant_denied
        )


@pytest.mark.asyncio
async def test_concurrent_submit_same_key_different_leaves_yields_one_winner(
    env: LeaveEnv,
) -> None:
    async with make_client() as client:
        student_headers = await login(client, STUDENT)
        draft1 = await _create_draft(
            client, student_headers, key="race-submit-draft-1", payload=_valid_payload(env)
        )
        draft2 = await _create_draft(
            client, student_headers, key="race-submit-draft-2", payload=_valid_payload(env)
        )
        shared_key = "race-shared-submit-key"

        async def _submit_racing(leave_id: str) -> Any:
            return await client.post(
                f"/api/v1/campus/leaves/{leave_id}/submit",
                headers={**student_headers, "Idempotency-Key": shared_key},
            )

        responses = await asyncio.gather(
            _submit_racing(draft1["id"]), _submit_racing(draft2["id"])
        )
        statuses = sorted(response.status_code for response in responses)
        assert statuses == [200, 409], [response.text for response in responses]
        conflict = next(response for response in responses if response.status_code == 409)
        assert conflict.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"

        leave_rows = await rows(
            "select id, status, submit_idempotency_key from leave_requests "
            "where id in (:id1, :id2)",
            id1=UUID(draft1["id"]),
            id2=UUID(draft2["id"]),
        )
        statuses_by_leave = {row["status"] for row in leave_rows}
        assert statuses_by_leave == {"DRAFT", "PENDING"}
        submissions = await rows(
            "select id from approval_requests where leave_request_id in (:id1, :id2)",
            id1=UUID(draft1["id"]),
            id2=UUID(draft2["id"]),
        )
        assert len(submissions) == 1
        assert any(
            row["resource_id"] == draft1["id"] or row["resource_id"] == draft2["id"]
            for row in await _audit_rows("campus.leave.access.denied")
        )


@pytest.mark.asyncio
async def test_withdraw_and_approve_race_yields_one_consistent_outcome(
    env: LeaveEnv,
) -> None:
    async with make_client() as client:
        student_headers = await login(client, STUDENT)
        teacher_headers = await login(client, HEAD_TEACHER)
        draft = await _create_draft(
            client, student_headers, key="race-wa-draft-01", payload=_valid_payload(env)
        )
        submitted = await _submit(
            client, student_headers, draft["id"], key="race-wa-submit-01"
        )
        approval_id = submitted["approval_request_id"]

        async def _withdraw() -> Any:
            return await client.post(
                f"/api/v1/campus/leaves/{draft['id']}/withdraw", headers=student_headers
            )

        async def _approve() -> Any:
            return await client.post(
                f"/api/v1/school/approvals/{approval_id}/approve",
                headers={**teacher_headers, "Idempotency-Key": "race-wa-approve-01"},
                json={"reason": "同意请假"},
            )

        responses = await asyncio.gather(_withdraw(), _approve())
        assert sorted(response.status_code for response in responses) == [200, 409]
        final = (
            await rows(
                "select r.status as request_status, r.result as request_result, "
                "l.status as leave_status from approval_requests r "
                "join leave_requests l on l.id = r.leave_request_id where r.id = :id",
                id=UUID(approval_id),
            )
        )[0]
        final_actions = await rows(
            "select action from approval_actions where request_id = :id "
            "and action in ('approve', 'reject', 'cancel')",
            id=UUID(approval_id),
        )
        assert len(final_actions) == 1
        if final["leave_status"] == "APPROVED":
            assert final["request_status"] == "APPROVED"
            assert final_actions[0]["action"] == "approve"
        else:
            assert final["leave_status"] == "WITHDRAWN"
            assert final["request_status"] == "CANCELLED"
            assert final_actions[0]["action"] == "cancel"


@pytest.mark.asyncio
async def test_list_my_leaves_cursor_pagination(env: LeaveEnv) -> None:
    async with make_client() as client:
        student_headers = await login(client, STUDENT)
        created: list[str] = []
        for index in range(3):
            draft = await _create_draft(
                client,
                student_headers,
                key=f"page-draft-000{index}",
                payload={"reason": f"分页草稿 {index}"},
            )
            created.append(draft["id"])

        first = await client.get("/api/v1/campus/leaves?limit=2", headers=student_headers)
        assert first.status_code == 200
        first_body = first.json()
        assert len(first_body["items"]) == 2
        assert first_body["next_cursor"] is not None
        second = await client.get(
            "/api/v1/campus/leaves",
            headers=student_headers,
            params={"limit": 2, "cursor": first_body["next_cursor"]},
        )
        assert second.status_code == 200
        second_body = second.json()
        assert len(second_body["items"]) == 1
        assert second_body["next_cursor"] is None
        seen = [item["id"] for item in first_body["items"] + second_body["items"]]
        assert sorted(seen) == sorted(created)
        invalid_cursor = await client.get(
            "/api/v1/campus/leaves", headers=student_headers, params={"cursor": "not-a-cursor"}
        )
        assert invalid_cursor.status_code == 400
        assert invalid_cursor.json()["detail"]["code"] == "INVALID_CURSOR"


@pytest.mark.asyncio
async def test_blank_approve_reason_is_normalized_to_none(env: LeaveEnv) -> None:
    async with make_client() as client:
        student_headers = await login(client, STUDENT)
        teacher_headers = await login(client, HEAD_TEACHER)
        draft = await _create_draft(
            client, student_headers, key="blank-reason-draft", payload=_valid_payload(env)
        )
        submitted = await _submit(
            client, student_headers, draft["id"], key="blank-reason-submit"
        )
        approval_id = submitted["approval_request_id"]
        approved = await client.post(
            f"/api/v1/school/approvals/{approval_id}/approve",
            headers=teacher_headers,
            json={"reason": "   "},
        )
        assert approved.status_code == 200, approved.text
        detail = (
            await client.get(f"/api/v1/campus/leaves/{draft['id']}", headers=student_headers)
        ).json()
        assert detail["status"] == "APPROVED"
        assert detail["decision_reason"] is None
        step = (
            await rows(
                "select comment from approval_steps where request_id = :id",
                id=UUID(approval_id),
            )
        )[0]
        action = (
            await rows(
                "select reason from approval_actions where request_id = :id and action = 'approve'",
                id=UUID(approval_id),
            )
        )[0]
        assert step["comment"] is None
        assert action["reason"] is None


@pytest.mark.asyncio
async def test_update_draft_clears_stale_class_snapshot_when_unassigned(
    env: LeaveEnv,
) -> None:
    async with make_client() as client:
        student_headers = await login(client, STUDENT)
        draft = await _create_draft(
            client,
            student_headers,
            key="snapshot-draft-001",
            payload={"reason": "转班前填写的草稿"},
        )
        assert draft["class_id"] == str(env.class_a1_id)
        assert draft["class_name"] == "高一(1)班"
        await execute(
            "update students set class_id = null where user_id = :uid",
            uid=env.student_id,
        )
        updated = await client.patch(
            f"/api/v1/campus/leaves/{draft['id']}",
            headers=student_headers,
            json=_valid_payload(env),
        )
        assert updated.status_code == 200, updated.text
        body = updated.json()
        assert body["class_id"] is None
        assert body["class_name"] is None
        assert body["student_name"] == "张三"
        submit = await client.post(
            f"/api/v1/campus/leaves/{draft['id']}/submit",
            headers={**student_headers, "Idempotency-Key": "snapshot-submit-001"},
        )
        assert submit.status_code == 422
        assert submit.json()["detail"]["code"] == "LEAVE_CLASS_NOT_ASSIGNED"
        assert submit.json()["detail"]["field"] == "class_id"
@pytest.mark.asyncio
async def test_form_context_profile_options_and_scope(env: LeaveEnv) -> None:
    async with make_client() as client:
        headers = await login(client, STUDENT)
        response = await client.get("/api/v1/campus/leaves/form-context", headers=headers)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["student_name"] == "张三"
        assert body["student_no"] == "S2026001"
        assert body["class_id"] == str(env.class_a1_id)
        assert body["class_name"] == "高一(1)班"
        assert body["blockers"] == []
        assert body["approvers"] == [
            {
                "id": str(env.head_teacher_id),
                "display_name": "测试用户",
                "roles": ["HEAD_TEACHER"],
            },
            {
                "id": str(env.counselor_id),
                "display_name": "测试用户",
                "roles": ["COUNSELOR"],
            },
        ]
        for option in body["approvers"]:
            assert set(option) == {"id", "display_name", "roles"}
        assert "login_id" not in response.text and "email" not in response.text

        # 仅持待办码、无请假审批权限的班主任仍应出现在选项里（D4-A：动作时再校验权限）
        class2_headers = await login(client, STUDENT_CLASS2)
        class2 = await client.get("/api/v1/campus/leaves/form-context", headers=class2_headers)
        assert class2.status_code == 200, class2.text
        assert class2.json()["class_name"] == "高一(2)班"
        assert class2.json()["blockers"] == []
        assert [item["id"] for item in class2.json()["approvers"]] == [
            str(env.no_perm_approver_id)
        ]

        unassigned_headers = await login(client, STUDENT_UNASSIGNED)
        unassigned = await client.get(
            "/api/v1/campus/leaves/form-context", headers=unassigned_headers
        )
        assert unassigned.status_code == 200, unassigned.text
        unassigned_body = unassigned.json()
        assert unassigned_body["student_name"] == "未分班学生"
        assert unassigned_body["class_id"] is None and unassigned_body["class_name"] is None
        assert unassigned_body["approvers"] == []
        assert unassigned_body["blockers"] == ["LEAVE_CLASS_NOT_ASSIGNED"]

        noprofile_headers = await login(client, STUDENT_NOPROFILE)
        noprofile = await client.get(
            "/api/v1/campus/leaves/form-context", headers=noprofile_headers
        )
        assert noprofile.status_code == 200, noprofile.text
        noprofile_body = noprofile.json()
        assert noprofile_body["student_name"] is None and noprofile_body["student_no"] is None
        assert noprofile_body["approvers"] == []
        assert set(noprofile_body["blockers"]) == {
            "LEAVE_STUDENT_PROFILE_INCOMPLETE",
            "LEAVE_CLASS_NOT_ASSIGNED",
        }

        b_headers = await login(client, B_STUDENT, school_code=SCHOOL_B)
        b_context = await client.get("/api/v1/campus/leaves/form-context", headers=b_headers)
        assert b_context.status_code == 200, b_context.text
        b_body = b_context.json()
        assert b_body["student_name"] == "跨租学生"
        assert b_body["class_name"] == "高一(1)班"
        assert [item["id"] for item in b_body["approvers"]] == [str(env.b_teacher_id)]

        noperm_headers = await login(client, STUDENT_NOPERM)
        noperm = await client.get("/api/v1/campus/leaves/form-context", headers=noperm_headers)
        assert noperm.status_code == 403

        platform_headers = await login_platform(client, PLATFORM_OPERATOR, password=PASSWORD)
        platform = await client.get(
            "/api/v1/campus/leaves/form-context", headers=platform_headers
        )
        assert platform.status_code == 403


@pytest.mark.asyncio
async def test_form_context_merges_dual_role_and_reports_missing_approvers(
    env: LeaveEnv,
) -> None:
    async with make_client() as client:
        headers = await login(client, STUDENT)
        # 同一人兼任班主任与辅导员：合并为一条、roles 含两项；空白 display_name 归一为 null
        await execute(
            "update classes set counselor_id = head_teacher_id where id = :cid",
            cid=env.class_a1_id,
        )
        await execute(
            "update users set display_name = '   ' where id = :uid",
            uid=env.head_teacher_id,
        )
        merged = await client.get("/api/v1/campus/leaves/form-context", headers=headers)
        assert merged.status_code == 200, merged.text
        assert merged.json()["approvers"] == [
            {
                "id": str(env.head_teacher_id),
                "display_name": None,
                "roles": ["HEAD_TEACHER", "COUNSELOR"],
            }
        ]
        assert merged.json()["blockers"] == []

        # 班级既无班主任也无辅导员：返回空选项与阻塞码
        await execute(
            "update classes set head_teacher_id = null, counselor_id = null where id = :cid",
            cid=env.class_a1_id,
        )
        empty = await client.get("/api/v1/campus/leaves/form-context", headers=headers)
        assert empty.status_code == 200, empty.text
        assert empty.json()["approvers"] == []
        assert empty.json()["blockers"] == ["LEAVE_APPROVER_UNAVAILABLE"]

        # 唯一候选项是学生本人：与提交校验同源排除本人，给出无可审批人阻塞码
        await execute(
            "update classes set head_teacher_id = :sid, counselor_id = null where id = :cid",
            sid=env.student_id,
            cid=env.class_a1_id,
        )
        self_only = await client.get("/api/v1/campus/leaves/form-context", headers=headers)
        assert self_only.status_code == 200, self_only.text
        assert self_only.json()["approvers"] == []
        assert self_only.json()["blockers"] == ["LEAVE_APPROVER_UNAVAILABLE"]
