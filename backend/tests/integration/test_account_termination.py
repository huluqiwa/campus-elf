"""M5 DEL-01/02/03 + APV-04 集成测试（真实 PG + Redis + 租户 RLS 登录角色）。

覆盖：自助/管理员提交与幂等、重复申请、唯一超管拦截、审批可见性与自批 403、
通过副作用（5 天只读保留期、token_version+1、刷新令牌撤销、通知、审计）、
驳回、保留期只读门禁、通知降级、并发审批收敛。
"""

import asyncio
import json
import os
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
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
from tests.support.auth import login_tenant, seed_tenant_user
from tests.support.db import clean_test_data, database_url, make_test_engine, upgrade_test_database
from tests.support.dsn import assert_test_database_dsn

pytestmark = [pytest.mark.integration]

SCHOOL_A = "SCH-TERM-A"
SCHOOL_B = "SCH-TERM-B"
PASSWORD = "Term-Test-Pass-1"

STUDENT = "term-student"
STUDENT_NOPERM = "term-student-noperm"
STUDENT_NOEMAIL = "term-student-noemail"
ADMIN = "term-admin"
APPROVER1 = "term-approver1"
APPROVER2 = "term-approver2"
TODO_ONLY = "term-todo-only"
DUAL = "term-dual"
SUPER1 = "term-super1"
SUPER2 = "term-super2"
B_STUDENT = "term-b-student"


@dataclass(frozen=True)
class TermEnv:
    tenant_a: UUID
    tenant_b: UUID
    student_id: UUID
    student_noperm_id: UUID
    student_noemail_id: UUID
    admin_id: UUID
    approver1_id: UUID
    approver2_id: UUID
    todo_only_id: UUID
    dual_id: UUID
    super_admin1_id: UUID
    super_admin2_id: UUID
    b_student_id: UUID


async def _attach_super_admin(engine: AsyncEngine, tenant_id: UUID, user_id: UUID) -> None:
    factory_engine = engine
    async with factory_engine.begin() as conn:
        role_id = await conn.scalar(
            text(
                "insert into roles (tenant_id, code, name, is_system) "
                "values (:tid, 'school_super_admin', '校方超管', true) "
                "on conflict (tenant_id, code) do update set name = excluded.name returning id"
            ),
            {"tid": tenant_id},
        )
        await conn.execute(
            text(
                "insert into user_roles (tenant_id, user_id, role_id) "
                "values (:tid, :uid, :rid) on conflict do nothing"
            ),
            {"tid": tenant_id, "uid": user_id, "rid": role_id},
        )


async def _seed_data(engine: AsyncEngine) -> TermEnv:
    tenant_a, student_id = await seed_tenant_user(
        engine, school_code=SCHOOL_A, login_id=STUDENT, password=PASSWORD,
        user_type="student", email="term-student@example.test",
        permissions=(
            "campus.account_termination.request",
            "campus.account_termination.appeal",
            "campus.message.view",
        ),
        scope_types=("self",),
    )
    _, student_noperm_id = await seed_tenant_user(
        engine, school_code=SCHOOL_A, login_id=STUDENT_NOPERM, password=PASSWORD,
        user_type="student", permissions=(), scope_types=("self",),
    )
    _, student_noemail_id = await seed_tenant_user(
        engine, school_code=SCHOOL_A, login_id=STUDENT_NOEMAIL, password=PASSWORD,
        user_type="student",
        permissions=("campus.account_termination.request", "campus.account_termination.appeal"),
        scope_types=("self",),
    )
    _, admin_id = await seed_tenant_user(
        engine, school_code=SCHOOL_A, login_id=ADMIN, password=PASSWORD,
        user_type="school_admin", email="term-admin@example.test",
        permissions=("school.account_termination.request",), scope_types=("school",),
    )
    approver_perms = (
        "school.approval.todo",
        "school.approval.account_termination",
        "school.account_termination.appeal",
        "school.account_termination.freeze",
    )
    _, approver1_id = await seed_tenant_user(
        engine, school_code=SCHOOL_A, login_id=APPROVER1, password=PASSWORD,
        user_type="teacher", email="term-approver1@example.test",
        permissions=approver_perms, scope_types=("school",),
    )
    _, approver2_id = await seed_tenant_user(
        engine, school_code=SCHOOL_A, login_id=APPROVER2, password=PASSWORD,
        user_type="teacher", permissions=approver_perms, scope_types=("school",),
    )
    _, todo_only_id = await seed_tenant_user(
        engine, school_code=SCHOOL_A, login_id=TODO_ONLY, password=PASSWORD,
        user_type="teacher", permissions=("school.approval.todo",), scope_types=("school",),
    )
    _, dual_id = await seed_tenant_user(
        engine, school_code=SCHOOL_A, login_id=DUAL, password=PASSWORD,
        user_type="teacher",
        permissions=(
            "campus.account_termination.request",
            "campus.account_termination.appeal",
            "school.approval.todo",
            "school.approval.account_termination",
        ),
        scope_types=("self", "school"),
    )
    _, super_admin1_id = await seed_tenant_user(
        engine, school_code=SCHOOL_A, login_id=SUPER1, password=PASSWORD,
        user_type="school_admin",
        permissions=(
            "campus.account_termination.request",
            "campus.account_termination.appeal",
            "school.approval.todo",
        ),
    )
    _, super_admin2_id = await seed_tenant_user(
        engine, school_code=SCHOOL_A, login_id=SUPER2, password=PASSWORD,
        user_type="school_admin", permissions=(),
    )
    await _attach_super_admin(engine, tenant_a, super_admin1_id)
    await _attach_super_admin(engine, tenant_a, super_admin2_id)
    tenant_b, b_student_id = await seed_tenant_user(
        engine, school_code=SCHOOL_B, login_id=B_STUDENT, password=PASSWORD,
        user_type="student",
        permissions=("campus.account_termination.request", "campus.account_termination.appeal"),
        scope_types=("self",),
    )
    await seed_tenant_user(
        engine, school_code=SCHOOL_B, login_id="term-b-admin", password=PASSWORD,
        user_type="school_admin",
        permissions=(
            "school.account_termination.appeal",
            "school.account_termination.freeze",
        ),
        scope_types=("school",),
    )
    return TermEnv(
        tenant_a=tenant_a, tenant_b=tenant_b, student_id=student_id,
        student_noperm_id=student_noperm_id, student_noemail_id=student_noemail_id,
        admin_id=admin_id, approver1_id=approver1_id, approver2_id=approver2_id,
        todo_only_id=todo_only_id, dual_id=dual_id, super_admin1_id=super_admin1_id,
        super_admin2_id=super_admin2_id, b_student_id=b_student_id,
    )


@asynccontextmanager
async def term_env(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[TermEnv]:
    admin_engine = make_test_engine("admin")
    try:
        await clean_test_data(admin_engine)
        env = await _seed_data(admin_engine)
    finally:
        await admin_engine.dispose()
    monkeypatch.setenv("DATABASE_URL", database_url("tenant"))
    monkeypatch.setenv("PLATFORM_DATABASE_URL", database_url("platform"))
    monkeypatch.setenv("REDIS_URL", os.environ["TEST_REDIS_URL"])
    monkeypatch.setenv("REDIS_PREFIX", f"term-test-{uuid4().hex[:8]}")
    monkeypatch.setenv("DEV_SKIP_FILE_SCAN", "false")
    get_settings.cache_clear()
    await revocation.reset_client()
    try:
        yield env
    finally:
        await revocation.reset_client()
        await dispose_engine()
        get_settings.cache_clear()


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


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test")


def _idem(key: str) -> dict[str, str]:
    return {"Idempotency-Key": key}


async def _login(
    client: AsyncClient, login_id: str, school_code: str = SCHOOL_A
) -> dict[str, str]:
    return await login_tenant(
        client, school_code=school_code, login_id=login_id, password=PASSWORD
    )


async def _login_tokens(client: AsyncClient, login_id: str) -> dict[str, Any]:
    resp = await client.post(
        "/api/v1/auth/login",
        json={"realm": "tenant", "school_code": SCHOOL_A, "login_id": login_id, "password": PASSWORD},
    )
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


async def _rows(sql: str, **params: Any) -> list[Any]:
    engine = make_test_engine("admin")
    try:
        async with engine.connect() as conn:
            return list((await conn.execute(text(sql), params)).mappings().all())
    finally:
        await engine.dispose()


async def _execute(sql: str, **params: Any) -> None:
    engine = make_test_engine("admin")
    try:
        async with engine.begin() as conn:
            await conn.execute(text(sql), params)
    finally:
        await engine.dispose()


async def _audit(action: str) -> list[Any]:
    return await _rows(
        "select action, result, resource_id, actor_id, metadata_json "
        "from audit_logs where action = :action order by sequence asc",
        action=action,
    )


def _meta(row: Any) -> dict[str, Any]:
    value = row["metadata_json"]
    return value if isinstance(value, dict) else json.loads(value)


async def _admin_submit(
    client: AsyncClient, headers: dict[str, str], subject_id: UUID, reason: str, key: str
) -> Any:
    return await client.post(
        "/api/v1/school/account-terminations",
        headers={**headers, **_idem(key)},
        json={"subject_user_id": str(subject_id), "reason": reason},
    )


@pytest.mark.asyncio
async def test_self_submit_idempotency_and_validation(env: TermEnv) -> None:
    async with _client() as client:
        headers = await _login(client, STUDENT)
        noperm = await _login(client, STUDENT_NOPERM)

        missing = await client.post(
            "/api/v1/campus/account-termination", headers=headers, json={}
        )
        assert missing.status_code == 422
        assert missing.json()["detail"]["code"] == "IDEMPOTENCY_KEY_INVALID"

        created = await client.post(
            "/api/v1/campus/account-termination",
            headers={**headers, **_idem("self-key-0001")},
            json={"reason": "  想注销账号  "},
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["status"] == "PENDING_APPROVAL"
        assert body["initiator_type"] == "SELF"
        assert body["subject_user_id"] == str(env.student_id)
        assert body["requested_by"] == str(env.student_id)
        assert body["replayed"] is False
        assert body["retention_start_at"] is None and body["retention_end_at"] is None
        approval_id = body["approval_request_id"]
        assert approval_id is not None

        term = await _rows(
            "select * from account_termination_requests where id = :id", id=UUID(body["id"])
        )
        assert len(term) == 1 and term[0]["status"] == "PENDING_APPROVAL"
        assert term[0]["initiator_type"] == "SELF"
        events = await _rows(
            "select event_type, actor_id, reason from account_termination_events "
            "where request_id = :id",
            id=UUID(body["id"]),
        )
        assert [(e["event_type"], e["reason"]) for e in events] == [("submitted", "想注销账号")]
        approvals = await _rows(
            "select ar.status, ar.account_termination_request_id, ar.payload_json, at.code "
            "from approval_requests ar join approval_types at on at.id = ar.type_id "
            "where ar.id = :id",
            id=UUID(approval_id),
        )
        assert len(approvals) == 1
        assert approvals[0]["code"] == "ACCOUNT_TERMINATION"
        assert approvals[0]["account_termination_request_id"] == UUID(body["id"])
        payload = approvals[0]["payload_json"]
        if not isinstance(payload, dict):
            payload = json.loads(payload)
        assert payload["reason"] == "想注销账号"
        assert payload["subject_login_id"] == STUDENT
        steps = await _rows(
            "select approver_id from approval_steps where request_id = :id", id=UUID(approval_id)
        )
        assert len(steps) == 1 and steps[0]["approver_id"] is None
        audits = await _audit("campus.account_termination.requested")
        assert len(audits) == 1 and audits[0]["actor_id"] == env.student_id

        replay = await client.post(
            "/api/v1/campus/account-termination",
            headers={**headers, **_idem("self-key-0001")},
            json={"reason": "想注销账号"},
        )
        assert replay.status_code == 201
        assert replay.json()["id"] == body["id"] and replay.json()["replayed"] is True
        assert len(await _rows("select id from account_termination_requests")) == 1
        assert len(await _audit("campus.account_termination.requested")) == 1

        reused = await client.post(
            "/api/v1/campus/account-termination",
            headers={**headers, **_idem("self-key-0001")},
            json={"reason": "换了理由"},
        )
        assert reused.status_code == 409
        assert reused.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"
        denied = await _audit("campus.account_termination.denied")
        assert any(_meta(d)["code"] == "IDEMPOTENCY_KEY_REUSED" for d in denied)
        assert any(_meta(d)["code"] == "IDEMPOTENCY_KEY_INVALID" for d in denied)

        again = await client.post(
            "/api/v1/campus/account-termination",
            headers={**headers, **_idem("self-key-0002")},
            json={},
        )
        assert again.status_code == 409
        assert again.json()["detail"]["code"] == "ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS"

        forbidden = await client.post(
            "/api/v1/campus/account-termination",
            headers={**noperm, **_idem("self-key-0003")},
            json={},
        )
        assert forbidden.status_code == 403
        perm_denied = await _audit("auth.permission.denied")
        assert len(perm_denied) >= 1


@pytest.mark.asyncio
async def test_admin_submit_notification_and_validations(env: TermEnv) -> None:
    async with _client() as client:
        admin = await _login(client, ADMIN)
        todo_only = await _login(client, TODO_ONLY)

        missing_key = await client.post(
            "/api/v1/school/account-terminations",
            headers=admin,
            json={"subject_user_id": str(env.student_id), "reason": "缺幂等键"},
        )
        assert missing_key.status_code == 422
        assert missing_key.json()["detail"]["code"] == "IDEMPOTENCY_KEY_INVALID"

        created = await _admin_submit(
            client, admin, env.student_id, "  涉及违规需要撤权  ", "admin-key-0001"
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["initiator_type"] == "ADMIN"
        assert body["requested_by"] == str(env.admin_id)
        assert body["subject_user_id"] == str(env.student_id)

        messages = await _rows(
            "select m.id, m.sender_id, m.receiver_id, t.subject, m.content, m.template_code, "
            "m.idempotency_key from messages m join message_threads t on t.id = m.thread_id "
            "where m.template_code = 'ACCOUNT_TERMINATION_REQUESTED'"
        )
        assert len(messages) == 1
        msg = messages[0]
        assert msg["sender_id"] == env.admin_id and msg["receiver_id"] == env.student_id
        assert msg["subject"] == "账号删除/撤权申请通知"
        assert msg["idempotency_key"] == f"account-termination-requested-{body['id']}"
        assert "涉及违规需要撤权" not in msg["content"]
        deliveries = await _rows(
            "select channel, status from message_deliveries where message_id = :mid",
            mid=msg["id"],
        )
        assert len(deliveries) >= 1 and deliveries[0]["channel"] == "EMAIL"
        outbox = await _rows("select event_type from outbox_events")
        assert any("message" in str(o["event_type"]) for o in outbox)
        audits = await _audit("school.account_termination.requested")
        assert len(audits) == 1
        meta = _meta(audits[0])
        assert meta["notified"] is True and meta["message_id"] == str(msg["id"])
        assert meta["subject_user_id"] == str(env.student_id)

        # 无邮箱目标：站内信照发、不排邮件
        noemail = await _admin_submit(
            client, admin, env.student_noemail_id, "无邮箱账号撤权", "admin-key-0002"
        )
        assert noemail.status_code == 201, noemail.text
        noemail_msg = await _rows(
            "select id from messages where receiver_id = :rid "
            "and template_code = 'ACCOUNT_TERMINATION_REQUESTED'",
            rid=env.student_noemail_id,
        )
        assert len(noemail_msg) == 1
        assert (
            await _rows(
                "select 1 from message_deliveries where message_id = :mid",
                mid=noemail_msg[0]["id"],
            )
            == []
        )

        self_target = await _admin_submit(client, admin, env.admin_id, "给自己撤权", "admin-key-0003")
        assert self_target.status_code == 422
        assert self_target.json()["detail"]["code"] == "ACCOUNT_TERMINATION_SELF_FORBIDDEN"
        missing_target = await _admin_submit(client, admin, uuid4(), "目标不存在", "admin-key-0004")
        assert missing_target.status_code == 404
        assert missing_target.json()["detail"]["code"] == "ACCOUNT_TERMINATION_SUBJECT_NOT_FOUND"
        cross_tenant = await _admin_submit(
            client, admin, env.b_student_id, "跨租目标", "admin-key-0005"
        )
        assert cross_tenant.status_code == 404
        no_reason = await _admin_submit(client, admin, env.student_noperm_id, "   ", "admin-key-0006")
        assert no_reason.status_code == 422
        assert no_reason.json()["detail"]["code"] == "ACCOUNT_TERMINATION_REASON_INVALID"
        await _execute(
            "update users set status = 'disabled' where id = :uid", uid=env.student_noperm_id
        )
        unavailable = await _admin_submit(
            client, admin, env.student_noperm_id, "停用账号", "admin-key-0007"
        )
        assert unavailable.status_code == 409
        assert unavailable.json()["detail"]["code"] == "ACCOUNT_TERMINATION_SUBJECT_UNAVAILABLE"

        denied = await _audit("school.account_termination.denied")
        codes = {_meta(row)["code"] for row in denied}
        assert {
            "IDEMPOTENCY_KEY_INVALID",
            "ACCOUNT_TERMINATION_SELF_FORBIDDEN",
            "ACCOUNT_TERMINATION_SUBJECT_NOT_FOUND",
            "ACCOUNT_TERMINATION_REASON_INVALID",
            "ACCOUNT_TERMINATION_SUBJECT_UNAVAILABLE",
        } <= codes

        forbidden = await _admin_submit(
            client, todo_only, env.student_id, "无权限", "admin-key-0008"
        )
        assert forbidden.status_code == 403


@pytest.mark.asyncio
async def test_approval_visibility_and_self_approval(env: TermEnv) -> None:
    async with _client() as client:
        admin = await _login(client, ADMIN)
        todo_only = await _login(client, TODO_ONLY)
        approver1 = await _login(client, APPROVER1)

        created = await _admin_submit(
            client, admin, env.student_id, "需要撤权", "vis-key-0001"
        )
        assert created.status_code == 201, created.text
        approval_id = created.json()["approval_request_id"]
        termination_id = created.json()["id"]

        todo_view = await client.get("/api/v1/school/approvals/todo", headers=todo_only)
        assert todo_view.status_code == 200, todo_view.text
        assert all(item["id"] != approval_id for item in todo_view.json()["items"])
        detail_view = await client.get(
            f"/api/v1/school/approvals/{approval_id}", headers=todo_only
        )
        assert detail_view.status_code == 404
        approve_by_todo_only = await client.post(
            f"/api/v1/school/approvals/{approval_id}/approve",
            headers={**todo_only, **_idem("vis-key-0002")},
            json={"reason": "同意"},
        )
        assert approve_by_todo_only.status_code == 403

        todo_approver = await client.get("/api/v1/school/approvals/todo", headers=approver1)
        assert todo_approver.status_code == 200
        assert any(item["id"] == approval_id for item in todo_approver.json()["items"])
        detail_ok = await client.get(
            f"/api/v1/school/approvals/{approval_id}", headers=approver1
        )
        assert detail_ok.status_code == 200, detail_ok.text
        assert detail_ok.json()["request"]["account_termination_request_id"] == termination_id

        # 提交人本人（同时持审批权限）不能审批自己的单
        dual = await _login(client, DUAL)
        self_created = await client.post(
            "/api/v1/campus/account-termination",
            headers={**dual, **_idem("vis-key-0003")},
            json={"reason": "自助注销"},
        )
        assert self_created.status_code == 201, self_created.text
        self_approval = self_created.json()["approval_request_id"]
        self_approve = await client.post(
            f"/api/v1/school/approvals/{self_approval}/approve",
            headers={**dual, **_idem("vis-key-0004")},
            json={"reason": "自己批"},
        )
        assert self_approve.status_code == 403
        assert self_approve.json()["detail"]["code"] == "SELF_APPROVAL_FORBIDDEN"

        # 被处理人本人（同时持审批权限）也不能审批针对自己的单
        target_created = await _admin_submit(
            client, admin, env.approver1_id, "针对审批人本人", "vis-key-0005"
        )
        assert target_created.status_code == 201, target_created.text
        target_approval = target_created.json()["approval_request_id"]
        subject_approve = await client.post(
            f"/api/v1/school/approvals/{target_approval}/approve",
            headers={**approver1, **_idem("vis-key-0006")},
            json={"reason": "自批"},
        )
        assert subject_approve.status_code == 403
        assert subject_approve.json()["detail"]["code"] == "SELF_APPROVAL_FORBIDDEN"
        pending = await _rows(
            "select status from account_termination_requests where id = :id",
            id=UUID(target_created.json()["id"]),
        )
        assert pending[0]["status"] == "PENDING_APPROVAL"


@pytest.mark.asyncio
async def test_approve_side_effects_and_readonly_gate(env: TermEnv) -> None:
    async with _client() as client:
        # 首登未改密账号进入只读保留期后仍可只读浏览（M1）
        await _execute(
            "update users set must_change_password = true where id = :uid", uid=env.student_id
        )
        student_tokens = await _login_tokens(client, STUDENT)
        student_headers = {"Authorization": f"Bearer {student_tokens['access_token']}"}
        admin = await _login(client, ADMIN)
        approver1 = await _login(client, APPROVER1)

        created = await _admin_submit(
            client, admin, env.student_id, "违规撤权", "approve-key-0001"
        )
        assert created.status_code == 201, created.text
        approval_id = created.json()["approval_request_id"]
        term_id = created.json()["id"]
        before_user = (
            await _rows("select status, token_version from users where id = :id", id=env.student_id)
        )[0]
        assert before_user["status"] == "active"

        resp = await client.post(
            f"/api/v1/school/approvals/{approval_id}/approve",
            headers={**approver1, **_idem("approve-key-0002")},
            json={"reason": "同意撤权"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "APPROVED"

        term = (
            await _rows(
                "select status, approved_by, retention_start_at, retention_end_at "
                "from account_termination_requests where id = :id",
                id=UUID(term_id),
            )
        )[0]
        assert term["status"] == "RETENTION_READONLY"
        assert term["approved_by"] == env.approver1_id
        start: datetime = term["retention_start_at"]
        end: datetime = term["retention_end_at"]
        assert end - start == timedelta(days=5)
        events = await _rows(
            "select event_type, actor_id from account_termination_events "
            "where request_id = :id and event_type = 'approved'",
            id=UUID(term_id),
        )
        assert len(events) == 1 and events[0]["actor_id"] == env.approver1_id

        after_user = (
            await _rows("select status, token_version from users where id = :id", id=env.student_id)
        )[0]
        assert after_user["status"] == "retention_readonly"
        assert after_user["token_version"] == before_user["token_version"] + 1
        tokens = await _rows(
            "select revoked_at, revoked_reason from refresh_tokens where user_id = :uid",
            uid=env.student_id,
        )
        assert len(tokens) >= 1
        assert all(t["revoked_at"] is not None and t["revoked_reason"] == "account_deleted" for t in tokens)

        msg_rows = await _rows(
            "select m.id, m.sender_id, m.receiver_id, t.subject, m.content from messages m "
            "join message_threads t on t.id = m.thread_id "
            "where m.template_code = 'ACCOUNT_TERMINATION_APPROVED'"
        )
        assert len(msg_rows) == 1
        msg = msg_rows[0]
        assert msg["sender_id"] == env.approver1_id and msg["receiver_id"] == env.student_id
        assert msg["subject"] == "账号删除/撤权申请已通过"
        assert "5 天保留期只读" in msg["content"] and "北京时间" in msg["content"]
        approved_audit = await _audit("school.account_termination.approved")
        assert len(approved_audit) == 1
        meta = _meta(approved_audit[0])
        assert meta["approval_request_id"] == approval_id
        assert meta["subject_user_id"] == str(env.student_id)
        assert meta["from_status"] == "PENDING_APPROVAL"
        assert meta["to_status"] == "RETENTION_READONLY"
        assert meta["sessions_revoked"] >= 1
        assert meta["notified"] is True and meta["message_id"] == str(msg["id"])

        # 旧 access 因 token_version 变化立即 401
        old_me = await client.get("/api/v1/auth/me", headers=student_headers)
        assert old_me.status_code == 401

        # 保留期只读：可重新登录、可读，可登出；写一律 403 + 审计
        new_tokens = await _login_tokens(client, STUDENT)
        read_headers = {"Authorization": f"Bearer {new_tokens['access_token']}"}
        me = await client.get("/api/v1/auth/me", headers=read_headers)
        assert me.status_code == 200, me.text
        assert me.json()["must_change_password"] is True
        inbox = await client.get("/api/v1/campus/messages", headers=read_headers)
        assert inbox.status_code == 200, inbox.text
        write_attempt = await client.post(
            "/api/v1/campus/account-termination",
            headers={**read_headers, **_idem("approve-key-0003")},
            json={},
        )
        assert write_attempt.status_code == 403
        assert write_attempt.headers.get("X-Auth-Error") == "ACCOUNT_RETENTION_READONLY"
        reset_attempt = await client.post(
            "/api/v1/auth/change-password",
            headers=read_headers,
            json={"current_password": PASSWORD, "new_password": "New-Term-Pass-2"},
        )
        assert reset_attempt.status_code == 403
        assert reset_attempt.headers.get("X-Auth-Error") == "ACCOUNT_RETENTION_READONLY"
        denied = await _audit("auth.account_retention_readonly.denied")
        assert len(denied) == 2
        assert all(d["actor_id"] == env.student_id for d in denied)
        assert _meta(denied[0])["method"] == "POST"

        refresh_resp = await client.post(
            "/api/v1/auth/refresh", json={"refresh_token": new_tokens["refresh_token"]}
        )
        assert refresh_resp.status_code == 200, refresh_resp.text
        rotated = refresh_resp.json()
        logout = await client.post(
            "/api/v1/auth/logout",
            headers={"Authorization": f"Bearer {rotated['access_token']}"},
            json={"refresh_token": rotated["refresh_token"]},
        )
        assert logout.status_code == 200, logout.text


@pytest.mark.asyncio
async def test_reject_flow_and_terminal_idempotency(env: TermEnv) -> None:
    async with _client() as client:
        admin = await _login(client, ADMIN)
        approver1 = await _login(client, APPROVER1)
        before = (
            await _rows("select status, token_version from users where id = :id", id=env.student_id)
        )[0]
        created = await _admin_submit(client, admin, env.student_id, "考虑撤权", "reject-key-0001")
        assert created.status_code == 201
        approval_id = created.json()["approval_request_id"]
        term_id = created.json()["id"]

        no_reason = await client.post(
            f"/api/v1/school/approvals/{approval_id}/reject",
            headers={**approver1, **_idem("reject-key-0002")},
            json={"reason": "   "},
        )
        assert no_reason.status_code == 422
        assert no_reason.json()["detail"]["code"] == "REJECT_REASON_REQUIRED"

        rejected = await client.post(
            f"/api/v1/school/approvals/{approval_id}/reject",
            headers={**approver1, **_idem("reject-key-0003")},
            json={"reason": "证据不足，驳回"},
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["status"] == "REJECTED"
        term = (
            await _rows(
                "select status, approved_by, retention_start_at from account_termination_requests "
                "where id = :id",
                id=UUID(term_id),
            )
        )[0]
        assert term["status"] == "REJECTED" and term["approved_by"] is None
        assert term["retention_start_at"] is None
        after = (
            await _rows("select status, token_version from users where id = :id", id=env.student_id)
        )[0]
        assert after["status"] == "active" and after["token_version"] == before["token_version"]
        events = await _rows(
            "select event_type from account_termination_events "
            "where request_id = :id and event_type = 'rejected'",
            id=UUID(term_id),
        )
        assert len(events) == 1
        msg = await _rows(
            "select m.receiver_id, t.subject from messages m "
            "join message_threads t on t.id = m.thread_id "
            "where m.template_code = 'ACCOUNT_TERMINATION_REJECTED'"
        )
        assert len(msg) == 1 and msg[0]["subject"] == "账号删除/撤权申请未通过"
        assert msg[0]["receiver_id"] == env.student_id
        audits = await _audit("school.account_termination.rejected")
        assert len(audits) == 1
        meta = _meta(audits[0])
        assert meta["reason"] == "证据不足，驳回" and meta["notified"] is True

        replay = await client.post(
            f"/api/v1/school/approvals/{approval_id}/reject",
            headers={**approver1, **_idem("reject-key-0003")},
            json={"reason": "证据不足，驳回"},
        )
        assert replay.status_code == 200, replay.text
        assert len(await _audit("school.account_termination.rejected")) == 1

        again = await client.post(
            f"/api/v1/school/approvals/{approval_id}/approve",
            headers={**approver1, **_idem("reject-key-0004")},
            json={"reason": "改判通过"},
        )
        assert again.status_code == 409
        assert again.json()["detail"]["code"] == "ACCOUNT_TERMINATION_NOT_PENDING"

        student = await _login(client, STUDENT)
        resubmit = await client.post(
            "/api/v1/campus/account-termination",
            headers={**student, **_idem("reject-key-0005")},
            json={"reason": "再次申请"},
        )
        assert resubmit.status_code == 201, resubmit.text

@pytest.mark.asyncio
async def test_approve_unavailable_subject_rolls_back(env: TermEnv) -> None:
    async with _client() as client:
        admin = await _login(client, ADMIN)
        approver1 = await _login(client, APPROVER1)
        created = await _admin_submit(client, admin, env.student_id, "待撤权", "unavail-key-0001")
        assert created.status_code == 201
        approval_id = created.json()["approval_request_id"]
        term_id = created.json()["id"]
        await _execute("update users set status = 'disabled' where id = :uid", uid=env.student_id)

        resp = await client.post(
            f"/api/v1/school/approvals/{approval_id}/approve",
            headers={**approver1, **_idem("unavail-key-0002")},
            json={"reason": "同意"},
        )
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "ACCOUNT_TERMINATION_SUBJECT_UNAVAILABLE"

        term = (
            await _rows("select status from account_termination_requests where id = :id", id=UUID(term_id))
        )[0]
        assert term["status"] == "PENDING_APPROVAL"
        approval = (
            await _rows("select status from approval_requests where id = :id", id=UUID(approval_id))
        )[0]
        assert approval["status"] == "PENDING"
        actions = await _rows(
            "select id from approval_actions where request_id = :id "
            "and action in ('approve', 'reject')",
            id=UUID(approval_id),
        )
        assert actions == []
        assert await _audit("school.account_termination.approved") == []
        assert (
            await _rows(
                "select id from messages where template_code = 'ACCOUNT_TERMINATION_APPROVED'"
            )
            == []
        )
        denied = await _audit("school.account_termination.approval.denied")
        assert any(_meta(d)["code"] == "ACCOUNT_TERMINATION_SUBJECT_UNAVAILABLE" for d in denied)


@pytest.mark.asyncio
async def test_unique_super_admin_routes_to_saas_review(env: TermEnv) -> None:
    async with _client() as client:
        admin = await _login(client, ADMIN)
        super1 = await _login(client, SUPER1)
        # 先把第二个超管停用，构造「唯一活跃超管」
        await _execute("update users set status = 'disabled' where id = :uid", uid=env.super_admin2_id)
        created = await _admin_submit(
            client, admin, env.super_admin1_id, "撤唯一超管", "super-key-0001"
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["status"] == "PENDING_SAAS_REVIEW"
        assert body["approval_request_id"] is None
        assert await _rows("select id from approval_requests") == []
        requested = await _audit("school.account_termination.requested")
        assert len(requested) == 1
        meta = _meta(requested[0])
        assert meta["routed_to"] == "saas_review"
        assert meta["approval_request_id"] is None and meta["notified"] is True
        row = (
            await _rows(
                "select status, approved_by, retention_start_at, retention_end_at "
                "from account_termination_requests where id = :id",
                id=UUID(body["id"]),
            )
        )[0]
        assert row["status"] == "PENDING_SAAS_REVIEW"
        assert row["approved_by"] is None
        assert row["retention_start_at"] is None and row["retention_end_at"] is None

        # 进行中（含等待平台复核）不允许重复提交
        duplicate = await client.post(
            "/api/v1/campus/account-termination",
            headers={**super1, **_idem("super-key-0002")},
            json={},
        )
        assert duplicate.status_code == 409
        assert duplicate.json()["detail"]["code"] == "ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS"

        # 恢复第二个超管后，对其中一名发起申请仍走本校审批
        await _execute("update users set status = 'active' where id = :uid", uid=env.super_admin2_id)
        allowed = await _admin_submit(
            client, admin, env.super_admin2_id, "两名超管时可为对方发起", "super-key-0003"
        )
        assert allowed.status_code == 201, allowed.text
        allowed_body = allowed.json()
        assert allowed_body["status"] == "PENDING_APPROVAL"
        assert allowed_body["approval_request_id"] is not None


@pytest.mark.asyncio
async def test_concurrent_approvals_single_winner(env: TermEnv) -> None:
    async with _client() as client:
        admin = await _login(client, ADMIN)
        approver1 = await _login(client, APPROVER1)
        approver2 = await _login(client, APPROVER2)
        created = await _admin_submit(client, admin, env.student_id, "并发审批", "race-key-0001")
        assert created.status_code == 201
        approval_id = created.json()["approval_request_id"]
        term_id = created.json()["id"]

        async def _approve(headers: dict[str, str], key: str) -> Any:
            return await client.post(
                f"/api/v1/school/approvals/{approval_id}/approve",
                headers={**headers, **_idem(key)},
                json={"reason": "同意"},
            )

        first, second = await asyncio.gather(
            _approve(approver1, "race-key-0002"), _approve(approver2, "race-key-0003")
        )
        codes = sorted([first.status_code, second.status_code])
        assert codes == [200, 409], (first.text, second.text)
        loser = first if first.status_code == 409 else second
        assert loser.json()["detail"]["code"] == "ACCOUNT_TERMINATION_NOT_PENDING"

        assert len(await _audit("school.account_termination.approved")) == 1
        events = await _rows(
            "select id from account_termination_events where request_id = :id "
            "and event_type = 'approved'",
            id=UUID(term_id),
        )
        assert len(events) == 1
        msgs = await _rows(
            "select id from messages where template_code = 'ACCOUNT_TERMINATION_APPROVED'"
        )
        assert len(msgs) == 1
        term = (
            await _rows("select status from account_termination_requests where id = :id", id=UUID(term_id))
        )[0]
        assert term["status"] == "RETENTION_READONLY"
        denied = await _audit("school.account_termination.approval.denied")
        assert any(_meta(d)["code"] == "ACCOUNT_TERMINATION_NOT_PENDING" for d in denied)

@pytest.mark.asyncio
async def test_concurrent_submissions_converge(env: TermEnv) -> None:
    async with _client() as client:
        student = await _login(client, STUDENT)

        async def _self_submit(
            headers: dict[str, str], key: str, reason: str
        ) -> Any:
            return await client.post(
                "/api/v1/campus/account-termination",
                headers={**headers, **_idem(key)},
                json={"reason": reason},
            )

        # 同键同载荷并发：一个创建、一个重放，单行/单事件/单审计
        first, second = await asyncio.gather(
            _self_submit(student, "race-sub-key-0001", "并发同键"),
            _self_submit(student, "race-sub-key-0001", "并发同键"),
        )
        assert sorted([first.status_code, second.status_code]) == [201, 201]
        assert first.json()["id"] == second.json()["id"]
        assert sorted([first.json()["replayed"], second.json()["replayed"]]) == [False, True]
        assert len(await _rows("select id from account_termination_requests")) == 1
        assert len(
            await _rows(
                "select id from account_termination_events where event_type = 'submitted'"
            )
        ) == 1
        assert len(await _audit("campus.account_termination.requested")) == 1

        # 同键异载荷并发：恰一成功、另一 409 IDEMPOTENCY_KEY_REUSED
        noemail = await _login(client, STUDENT_NOEMAIL)
        a, b = await asyncio.gather(
            _self_submit(noemail, "race-sub-key-0002", "理由甲"),
            _self_submit(noemail, "race-sub-key-0002", "理由乙"),
        )
        assert sorted([a.status_code, b.status_code]) == [201, 409], (a.text, b.text)
        loser = a if a.status_code == 409 else b
        assert loser.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"
        assert len(
            await _rows(
                "select id from account_termination_requests where subject_user_id = :uid",
                uid=env.student_noemail_id,
            )
        ) == 1
        assert any(
            _meta(d)["code"] == "IDEMPOTENCY_KEY_REUSED"
            for d in await _audit("campus.account_termination.denied")
        )

        # 异键并发同一用户：恰一成功、另一 409 ALREADY_IN_PROGRESS
        dual = await _login(client, DUAL)
        c, d = await asyncio.gather(
            _self_submit(dual, "race-sub-key-0003", "并发异键"),
            _self_submit(dual, "race-sub-key-0004", "并发异键"),
        )
        assert sorted([c.status_code, d.status_code]) == [201, 409], (c.text, d.text)
        conflict = c if c.status_code == 409 else d
        assert conflict.json()["detail"]["code"] == "ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS"
        assert len(
            await _rows(
                "select id from account_termination_requests where subject_user_id = :uid",
                uid=env.dual_id,
            )
        ) == 1
        assert any(
            _meta(d)["code"] == "ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS"
            for d in await _audit("campus.account_termination.denied")
        )

async def _retained_termination(
    client: AsyncClient, subject_id: UUID, key_prefix: str
) -> tuple[str, str]:
    """管理员发起并由 APPROVER1 审批通过，返回 (termination_id, approval_id)。"""

    admin = await _login(client, ADMIN)
    approver = await _login(client, APPROVER1)
    created = await _admin_submit(
        client, admin, subject_id, "撤权测试", f"{key_prefix}-submit"
    )
    assert created.status_code == 201, created.text
    body = created.json()
    approved = await client.post(
        f"/api/v1/school/approvals/{body['approval_request_id']}/approve",
        headers={**approver, **_idem(f"{key_prefix}-approve")},
        json={"reason": "同意撤权"},
    )
    assert approved.status_code == 200, approved.text
    return str(body["id"]), str(body["approval_request_id"])


@pytest.mark.asyncio
async def test_appeal_submit_idempotency_and_notification(env: TermEnv) -> None:
    async with _client() as client:
        term_id, _ = await _retained_termination(client, env.student_id, "appeal01")
        student = await _login(client, STUDENT)

        missing = await client.post(
            "/api/v1/campus/account-termination/appeal",
            headers=student,
            json={"reason": "误操作"},
        )
        assert missing.status_code == 422
        assert missing.json()["detail"]["code"] == "IDEMPOTENCY_KEY_INVALID"

        blank = await client.post(
            "/api/v1/campus/account-termination/appeal",
            headers={**student, **_idem("appeal01-blank")},
            json={"reason": "   "},
        )
        assert blank.status_code == 422
        assert blank.json()["detail"]["code"] == "ACCOUNT_TERMINATION_REASON_INVALID"

        before = (
            await _rows(
                "select account_termination_requests.status, "
                "account_termination_requests.retention_end_at, users.token_version "
                "from account_termination_requests "
                "join users on users.id = account_termination_requests.subject_user_id "
                "where account_termination_requests.id = :id",
                id=UUID(term_id),
            )
        )[0]
        assert before["status"] == "RETENTION_READONLY"
        token_version_before = before["token_version"]

        created = await client.post(
            "/api/v1/campus/account-termination/appeal",
            headers={**student, **_idem("appeal01-key")},
            json={"reason": "  误操作，申请复核  "},
        )
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["id"] == term_id and body["status"] == "APPEALED"
        assert body["replayed"] is False
        assert datetime.fromisoformat(body["retention_end_at"].replace("Z", "+00:00")) == before[
            "retention_end_at"
        ]

        row = (
            await _rows(
                "select status, appeal_submitted_at, freeze_started_at, freeze_reason "
                "from account_termination_requests where id = :id",
                id=UUID(term_id),
            )
        )[0]
        assert row["status"] == "APPEALED"
        assert row["appeal_submitted_at"] is not None
        assert row["freeze_started_at"] is None and row["freeze_reason"] is None
        user_row = (
            await _rows("select status, token_version from users where id = :id", id=env.student_id)
        )[0]
        assert user_row["status"] == "retention_readonly"
        assert user_row["token_version"] == token_version_before

        events = await _rows(
            "select event_type, actor_id, reason, idempotency_key, request_hash "
            "from account_termination_events where request_id = :id and event_type = 'appealed'",
            id=UUID(term_id),
        )
        assert len(events) == 1
        assert events[0]["actor_id"] == env.student_id
        assert events[0]["reason"] == "误操作，申请复核"
        assert events[0]["idempotency_key"] == "appeal01-key"
        assert len(events[0]["request_hash"]) == 64

        msgs = await _rows(
            "select m.sender_id, m.receiver_id, m.template_code, t.subject, m.content "
            "from messages m join message_threads t on t.id = m.thread_id "
            "where m.template_code = 'ACCOUNT_TERMINATION_APPEALED_ADMIN'"
        )
        assert len(msgs) == 1
        assert msgs[0]["sender_id"] == env.approver1_id
        assert msgs[0]["receiver_id"] == env.approver2_id
        assert msgs[0]["subject"] == "账号删除/撤权申诉待复核"
        assert "误操作" not in msgs[0]["content"]

        audits = await _audit("campus.account_termination.appealed")
        assert len(audits) == 1
        meta = _meta(audits[0])
        assert meta["from_status"] == "RETENTION_READONLY"
        assert meta["to_status"] == "APPEALED"
        assert meta["notified"] is True and meta["notified_count"] == 1
        assert "误操作" not in json.dumps(meta, ensure_ascii=False)

        replay = await client.post(
            "/api/v1/campus/account-termination/appeal",
            headers={**student, **_idem("appeal01-key")},
            json={"reason": "误操作，申请复核"},
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["replayed"] is True and replay.json()["id"] == term_id
        assert len(await _audit("campus.account_termination.appealed")) == 1
        assert (
            len(
                await _rows(
                    "select id from messages where template_code = 'ACCOUNT_TERMINATION_APPEALED_ADMIN'"
                )
            )
            == 1
        )

        reused = await client.post(
            "/api/v1/campus/account-termination/appeal",
            headers={**student, **_idem("appeal01-key")},
            json={"reason": "换一个理由"},
        )
        assert reused.status_code == 409
        assert reused.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"

        again = await client.post(
            "/api/v1/campus/account-termination/appeal",
            headers={**student, **_idem("appeal01-key2")},
            json={"reason": "重复申诉"},
        )
        assert again.status_code == 409
        assert again.json()["detail"]["code"] == "ACCOUNT_TERMINATION_NOT_APPEALABLE"

        blocked = await client.post(
            "/api/v1/campus/account-termination",
            headers={**student, **_idem("appeal01-write")},
            json={},
        )
        assert blocked.status_code == 403
        assert blocked.headers.get("X-Auth-Error") == "ACCOUNT_RETENTION_READONLY"

        denied = await _audit("campus.account_termination.appeal.denied")
        codes = {_meta(d)["code"] for d in denied}
        assert {
            "IDEMPOTENCY_KEY_INVALID",
            "ACCOUNT_TERMINATION_REASON_INVALID",
            "IDEMPOTENCY_KEY_REUSED",
            "ACCOUNT_TERMINATION_NOT_APPEALABLE",
        } <= codes


@pytest.mark.asyncio
async def test_appeal_review_maintain_extends_retention(env: TermEnv) -> None:
    async with _client() as client:
        term_id, _ = await _retained_termination(client, env.student_id, "maint02")
        student = await _login(client, STUDENT)
        approver2 = await _login(client, APPROVER2)
        submitted = await client.post(
            "/api/v1/campus/account-termination/appeal",
            headers={**student, **_idem("maint02-appeal")},
            json={"reason": "希望复核"},
        )
        assert submitted.status_code == 200, submitted.text
        await _execute(
            "update account_termination_requests set appeal_submitted_at = now() - interval '2 hours' "
            "where id = :id",
            id=UUID(term_id),
        )
        before = (
            await _rows(
                "select retention_end_at from account_termination_requests where id = :id",
                id=UUID(term_id),
            )
        )[0]
        user_before = (
            await _rows("select token_version from users where id = :id", id=env.student_id)
        )[0]

        missing = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/appeal-review",
            headers=approver2,
            json={"decision": "maintain", "reason": "维持"},
        )
        assert missing.status_code == 422
        assert missing.json()["detail"]["code"] == "IDEMPOTENCY_KEY_INVALID"

        bad_decision = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/appeal-review",
            headers={**approver2, **_idem("maint02-bad")},
            json={"decision": "bogus", "reason": "非法结论"},
        )
        assert bad_decision.status_code == 422
        assert bad_decision.json()["detail"]["code"] == "ACCOUNT_TERMINATION_DECISION_INVALID"

        reviewed = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/appeal-review",
            headers={**approver2, **_idem("maint02-key")},
            json={"decision": "maintain", "reason": "申诉不成立，维持原处理"},
        )
        assert reviewed.status_code == 200, reviewed.text
        body = reviewed.json()
        assert body["status"] == "RETENTION_READONLY" and body["replayed"] is False
        row = (
            await _rows(
                "select status, appeal_submitted_at, freeze_started_at, retention_end_at "
                "from account_termination_requests where id = :id",
                id=UUID(term_id),
            )
        )[0]
        assert row["status"] == "RETENTION_READONLY"
        assert row["appeal_submitted_at"] is None
        delta = row["retention_end_at"] - before["retention_end_at"]
        assert timedelta(hours=2) <= delta <= timedelta(hours=2, seconds=30)
        assert row["retention_end_at"] == datetime.fromisoformat(
            body["retention_end_at"].replace("Z", "+00:00")
        )
        user_after = (
            await _rows("select status, token_version from users where id = :id", id=env.student_id)
        )[0]
        assert user_after["status"] == "retention_readonly"
        assert user_after["token_version"] == user_before["token_version"]

        events = await _rows(
            "select event_type, actor_id, reason, idempotency_key "
            "from account_termination_events where request_id = :id "
            "and event_type = 'appeal_maintained'",
            id=UUID(term_id),
        )
        assert len(events) == 1
        assert events[0]["actor_id"] == env.approver2_id
        assert events[0]["reason"] == "申诉不成立，维持原处理"

        msgs = await _rows(
            "select m.receiver_id, m.sender_id, t.subject from messages m "
            "join message_threads t on t.id = m.thread_id "
            "where m.template_code = 'ACCOUNT_TERMINATION_APPEAL_MAINTAINED'"
        )
        assert len(msgs) == 1
        assert msgs[0]["receiver_id"] == env.student_id
        assert msgs[0]["sender_id"] == env.approver2_id
        assert msgs[0]["subject"] == "账号删除/撤权申诉复核结果：维持"

        audits = await _audit("school.account_termination.appeal_maintained")
        assert len(audits) == 1
        meta = _meta(audits[0])
        assert meta["decision"] == "maintain"
        assert meta["paused_seconds"] >= 7200
        assert meta["notified"] is True
        assert "申诉不成立" not in json.dumps(meta, ensure_ascii=False)

        replay = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/appeal-review",
            headers={**approver2, **_idem("maint02-key")},
            json={"decision": "maintain", "reason": "申诉不成立，维持原处理"},
        )
        assert replay.status_code == 200
        assert replay.json()["replayed"] is True
        assert len(await _audit("school.account_termination.appeal_maintained")) == 1

        blocked = await client.post(
            "/api/v1/campus/account-termination",
            headers={**student, **_idem("maint02-write")},
            json={},
        )
        assert blocked.status_code == 403
        assert blocked.headers.get("X-Auth-Error") == "ACCOUNT_RETENTION_READONLY"


@pytest.mark.asyncio
async def test_appeal_revoke_restores_active_and_revokes_sessions(env: TermEnv) -> None:
    async with _client() as client:
        term_id, _ = await _retained_termination(client, env.student_id, "revoke03")
        student = await _login(client, STUDENT)
        approver2 = await _login(client, APPROVER2)
        submitted = await client.post(
            "/api/v1/campus/account-termination/appeal",
            headers={**student, **_idem("revoke03-appeal")},
            json={"reason": "账号被误撤"},
        )
        assert submitted.status_code == 200, submitted.text
        before = (
            await _rows("select status, token_version from users where id = :id", id=env.student_id)
        )[0]

        reviewed = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/appeal-review",
            headers={**approver2, **_idem("revoke03-key")},
            json={"decision": "revoke", "reason": "申诉成立，撤销原处理"},
        )
        assert reviewed.status_code == 200, reviewed.text
        assert reviewed.json()["status"] == "REJECTED"
        assert reviewed.json()["replayed"] is False

        row = (
            await _rows(
                "select status, appeal_submitted_at, approved_by, retention_start_at, retention_end_at "
                "from account_termination_requests where id = :id",
                id=UUID(term_id),
            )
        )[0]
        assert row["status"] == "REJECTED"
        assert row["appeal_submitted_at"] is None
        assert row["approved_by"] == env.approver1_id
        assert row["retention_start_at"] is not None and row["retention_end_at"] is not None
        after = (
            await _rows("select status, token_version from users where id = :id", id=env.student_id)
        )[0]
        assert after["status"] == "active"
        assert after["token_version"] == before["token_version"] + 1
        tokens = await _rows(
            "select revoked_at, revoked_reason from refresh_tokens where user_id = :uid",
            uid=env.student_id,
        )
        assert len(tokens) >= 1
        assert all(t["revoked_at"] is not None for t in tokens)
        assert any(t["revoked_reason"] == "admin_revoke" for t in tokens)

        events = await _rows(
            "select event_type, actor_id, reason from account_termination_events "
            "where request_id = :id and event_type = 'appeal_revoked'",
            id=UUID(term_id),
        )
        assert len(events) == 1 and events[0]["reason"] == "申诉成立，撤销原处理"
        msgs = await _rows(
            "select m.receiver_id, m.sender_id, t.subject from messages m "
            "join message_threads t on t.id = m.thread_id "
            "where m.template_code = 'ACCOUNT_TERMINATION_APPEAL_REVOKED'"
        )
        assert len(msgs) == 1
        assert msgs[0]["receiver_id"] == env.student_id
        assert msgs[0]["sender_id"] == env.approver2_id
        assert msgs[0]["subject"] == "账号删除/撤权申诉复核结果：撤销"

        audits = await _audit("school.account_termination.appeal_revoked")
        assert len(audits) == 1
        meta = _meta(audits[0])
        assert meta["decision"] == "revoke"
        assert meta["from_status"] == "APPEALED" and meta["to_status"] == "REJECTED"
        assert meta["sessions_revoked"] >= 1 and meta["notified"] is True

        old_me = await client.get("/api/v1/auth/me", headers=student)
        assert old_me.status_code == 401
        active_headers = await _login(client, STUDENT)
        me = await client.get("/api/v1/auth/me", headers=active_headers)
        assert me.status_code == 200 and me.json()["user_id"] == str(env.student_id)
        active_user = (
            await _rows("select status from users where id = :id", id=env.student_id)
        )[0]
        assert active_user["status"] == "active"

        new_request = await client.post(
            "/api/v1/campus/account-termination",
            headers={**active_headers, **_idem("revoke03-new")},
            json={"reason": "恢复后重新申请"},
        )
        assert new_request.status_code == 201, new_request.text

        replay = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/appeal-review",
            headers={**approver2, **_idem("revoke03-key")},
            json={"decision": "revoke", "reason": "申诉成立，撤销原处理"},
        )
        assert replay.status_code == 200
        assert replay.json()["replayed"] is True
        assert len(await _audit("school.account_termination.appeal_revoked")) == 1


@pytest.mark.asyncio
async def test_freeze_unfreeze_with_extension(env: TermEnv) -> None:
    async with _client() as client:
        term_id, _ = await _retained_termination(client, env.student_id, "freeze04")
        student = await _login(client, STUDENT)
        approver2 = await _login(client, APPROVER2)
        user_before = (
            await _rows("select status, token_version from users where id = :id", id=env.student_id)
        )[0]

        missing = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/freeze",
            headers=approver2,
            json={"reason": "核实中"},
        )
        assert missing.status_code == 422
        assert missing.json()["detail"]["code"] == "IDEMPOTENCY_KEY_INVALID"

        blank = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/freeze",
            headers={**approver2, **_idem("freeze04-blank")},
            json={"reason": "   "},
        )
        assert blank.status_code == 422
        assert blank.json()["detail"]["code"] == "ACCOUNT_TERMINATION_REASON_INVALID"

        frozen = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/freeze",
            headers={**approver2, **_idem("freeze04-key")},
            json={"reason": "需要人工核实"},
        )
        assert frozen.status_code == 200, frozen.text
        assert frozen.json()["status"] == "FROZEN"
        row = (
            await _rows(
                "select status, freeze_started_at, freeze_reason, appeal_submitted_at, retention_end_at "
                "from account_termination_requests where id = :id",
                id=UUID(term_id),
            )
        )[0]
        assert row["status"] == "FROZEN"
        assert row["freeze_started_at"] is not None
        assert row["freeze_reason"] == "需要人工核实"
        assert row["appeal_submitted_at"] is None
        user_after_freeze = (
            await _rows("select status, token_version from users where id = :id", id=env.student_id)
        )[0]
        assert user_after_freeze["status"] == "retention_readonly"
        assert user_after_freeze["token_version"] == user_before["token_version"]

        events = await _rows(
            "select event_type, reason from account_termination_events "
            "where request_id = :id and event_type = 'frozen'",
            id=UUID(term_id),
        )
        assert len(events) == 1 and events[0]["reason"] == "需要人工核实"
        msgs = await _rows(
            "select m.receiver_id, t.subject from messages m "
            "join message_threads t on t.id = m.thread_id "
            "where m.template_code = 'ACCOUNT_TERMINATION_FROZEN'"
        )
        assert len(msgs) == 1 and msgs[0]["receiver_id"] == env.student_id
        assert msgs[0]["subject"] == "账号删除/撤权保留期已冻结"
        assert len(await _audit("school.account_termination.frozen")) == 1

        appeal_blocked = await client.post(
            "/api/v1/campus/account-termination/appeal",
            headers={**student, **_idem("freeze04-appeal")},
            json={"reason": "冻结时申诉"},
        )
        assert appeal_blocked.status_code == 409
        assert appeal_blocked.json()["detail"]["code"] == "ACCOUNT_TERMINATION_NOT_APPEALABLE"

        freeze_again = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/freeze",
            headers={**approver2, **_idem("freeze04-key2")},
            json={"reason": "重复冻结"},
        )
        assert freeze_again.status_code == 409
        assert freeze_again.json()["detail"]["code"] == "ACCOUNT_TERMINATION_NOT_FREEZABLE"

        await _execute(
            "update account_termination_requests set freeze_started_at = now() - interval '3 hours' "
            "where id = :id",
            id=UUID(term_id),
        )
        before_unfreeze = (
            await _rows(
                "select retention_end_at from account_termination_requests where id = :id",
                id=UUID(term_id),
            )
        )[0]

        bad_extend = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/unfreeze",
            headers={**approver2, **_idem("freeze04-bad")},
            json={"reason": "核实完成", "extend_days": 31},
        )
        assert bad_extend.status_code == 422
        assert bad_extend.json()["detail"]["code"] == "ACCOUNT_TERMINATION_EXTEND_INVALID"

        unfrozen = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/unfreeze",
            headers={**approver2, **_idem("unfreeze04-key")},
            json={"reason": "核实无误，延长保留期", "extend_days": 2},
        )
        assert unfrozen.status_code == 200, unfrozen.text
        assert unfrozen.json()["status"] == "RETENTION_READONLY"
        after = (
            await _rows(
                "select status, freeze_started_at, freeze_reason, retention_end_at "
                "from account_termination_requests where id = :id",
                id=UUID(term_id),
            )
        )[0]
        assert after["status"] == "RETENTION_READONLY"
        assert after["freeze_started_at"] is None and after["freeze_reason"] is None
        delta = after["retention_end_at"] - before_unfreeze["retention_end_at"]
        assert timedelta(hours=3, days=2) <= delta <= timedelta(hours=3, days=2, seconds=30)

        events = await _rows(
            "select event_type, reason from account_termination_events "
            "where request_id = :id and event_type = 'unfrozen'",
            id=UUID(term_id),
        )
        assert len(events) == 1 and events[0]["reason"] == "核实无误，延长保留期"
        msgs = await _rows(
            "select m.receiver_id, t.subject from messages m "
            "join message_threads t on t.id = m.thread_id "
            "where m.template_code = 'ACCOUNT_TERMINATION_UNFROZEN'"
        )
        assert len(msgs) == 1 and msgs[0]["receiver_id"] == env.student_id
        assert msgs[0]["subject"] == "账号删除/撤权保留期已复核恢复"

        audits = await _audit("school.account_termination.unfrozen")
        assert len(audits) == 1
        meta = _meta(audits[0])
        assert meta["extend_days"] == 2 and meta["paused_seconds"] >= 10800
        assert meta["notified"] is True

        replay = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/unfreeze",
            headers={**approver2, **_idem("unfreeze04-key")},
            json={"reason": "核实无误，延长保留期", "extend_days": 2},
        )
        assert replay.status_code == 200
        assert replay.json()["replayed"] is True
        assert len(await _audit("school.account_termination.unfrozen")) == 1

        again = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/unfreeze",
            headers={**approver2, **_idem("unfreeze04-key2")},
            json={"reason": "重复解冻"},
        )
        assert again.status_code == 409
        assert again.json()["detail"]["code"] == "ACCOUNT_TERMINATION_NOT_FROZEN"

        denied_freeze = await _audit("school.account_termination.freeze.denied")
        codes = {_meta(d)["code"] for d in denied_freeze}
        assert {
            "IDEMPOTENCY_KEY_INVALID",
            "ACCOUNT_TERMINATION_REASON_INVALID",
            "ACCOUNT_TERMINATION_NOT_FREEZABLE",
            "ACCOUNT_TERMINATION_EXTEND_INVALID",
            "ACCOUNT_TERMINATION_NOT_FROZEN",
        } <= codes


@pytest.mark.asyncio
async def test_appeal_freeze_cross_tenant_and_permission_denials(env: TermEnv) -> None:
    async with _client() as client:
        term_id, _ = await _retained_termination(client, env.student_id, "cross05")
        student = await _login(client, STUDENT)
        b_admin = await _login(client, "term-b-admin", SCHOOL_B)
        todo_only = await _login(client, TODO_ONLY)
        admin = await _login(client, ADMIN)

        cross_freeze = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/freeze",
            headers={**b_admin, **_idem("cross05-freeze")},
            json={"reason": "跨租冻结"},
        )
        assert cross_freeze.status_code == 404
        assert cross_freeze.json()["detail"]["code"] == "ACCOUNT_TERMINATION_NOT_FOUND"

        appealed = await client.post(
            "/api/v1/campus/account-termination/appeal",
            headers={**student, **_idem("cross05-appeal")},
            json={"reason": "申诉"},
        )
        assert appealed.status_code == 200, appealed.text
        cross_review = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/appeal-review",
            headers={**b_admin, **_idem("cross05-review")},
            json={"decision": "maintain", "reason": "跨租复核"},
        )
        assert cross_review.status_code == 404
        assert cross_review.json()["detail"]["code"] == "ACCOUNT_TERMINATION_NOT_FOUND"

        no_perm_freeze = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/freeze",
            headers={**todo_only, **_idem("cross05-noperm")},
            json={"reason": "无权限"},
        )
        assert no_perm_freeze.status_code == 403
        no_perm_review = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/appeal-review",
            headers={**admin, **_idem("cross05-noperm2")},
            json={"decision": "maintain", "reason": "无权限"},
        )
        assert no_perm_review.status_code == 403
        assert len(await _audit("auth.permission.denied")) >= 2

        b_student = await _login(client, B_STUDENT, SCHOOL_B)
        b_appeal = await client.post(
            "/api/v1/campus/account-termination/appeal",
            headers={**b_student, **_idem("cross05-bappeal")},
            json={"reason": "B 校无申请"},
        )
        assert b_appeal.status_code == 409
        assert b_appeal.json()["detail"]["code"] == "ACCOUNT_TERMINATION_NOT_APPEALABLE"

        denied_freeze = await _audit("school.account_termination.freeze.denied")
        assert any(
            _meta(d)["code"] == "ACCOUNT_TERMINATION_NOT_FOUND"
            and _meta(d)["termination_id"] == term_id
            for d in denied_freeze
        )
        denied_appeal = await _audit("school.account_termination.appeal.denied")
        assert any(
            _meta(d)["code"] == "ACCOUNT_TERMINATION_NOT_FOUND"
            and _meta(d)["termination_id"] == term_id
            for d in denied_appeal
        )
        denied_campus = await _audit("campus.account_termination.appeal.denied")
        assert any(
            _meta(d)["code"] == "ACCOUNT_TERMINATION_NOT_APPEALABLE" for d in denied_campus
        )
        row = (
            await _rows(
                "select status from account_termination_requests where id = :id", id=UUID(term_id)
            )
        )[0]
        assert row["status"] == "APPEALED"

@pytest.mark.asyncio
async def test_appeal_cycle_can_repeat_after_maintain(env: TermEnv) -> None:
    """M1 回归：维持后再次申诉/维持不得因通知幂等键冲突 500。"""

    async with _client() as client:
        term_id, _ = await _retained_termination(client, env.student_id, "apeatrepeat")
        student = await _login(client, STUDENT)
        approver2 = await _login(client, APPROVER2)

        for cycle in (1, 2):
            appealed = await client.post(
                "/api/v1/campus/account-termination/appeal",
                headers={**student, **_idem(f"apeatrepeat-appeal-{cycle}")},
                json={"reason": f"第 {cycle} 次申诉"},
            )
            assert appealed.status_code == 200, appealed.text
            assert appealed.json()["status"] == "APPEALED"
            maintained = await client.post(
                f"/api/v1/school/account-terminations/{term_id}/appeal-review",
                headers={**approver2, **_idem(f"apeatrepeat-maintain-{cycle}")},
                json={"decision": "maintain", "reason": f"第 {cycle} 次维持"},
            )
            assert maintained.status_code == 200, maintained.text
            assert maintained.json()["status"] == "RETENTION_READONLY"

        rows = await _rows(
            "select event_type, count(*) as n from account_termination_events "
            "where request_id = :id and event_type in ('appealed', 'appeal_maintained') "
            "group by event_type",
            id=UUID(term_id),
        )
        counts = {r["event_type"]: r["n"] for r in rows}
        assert counts == {"appealed": 2, "appeal_maintained": 2}
        admin_msgs = await _rows(
            "select id from messages where template_code = 'ACCOUNT_TERMINATION_APPEALED_ADMIN'"
        )
        assert len(admin_msgs) == 2
        maintained_msgs = await _rows(
            "select id from messages where template_code = 'ACCOUNT_TERMINATION_APPEAL_MAINTAINED'"
        )
        assert len(maintained_msgs) == 2
        term = (
            await _rows(
                "select status, appeal_submitted_at from account_termination_requests where id = :id",
                id=UUID(term_id),
            )
        )[0]
        assert term["status"] == "RETENTION_READONLY" and term["appeal_submitted_at"] is None


@pytest.mark.asyncio
async def test_freeze_cycle_can_repeat_after_unfreeze(env: TermEnv) -> None:
    """M1 回归：解冻后再次冻结/解冻不得因通知幂等键冲突 500。"""

    async with _client() as client:
        term_id, _ = await _retained_termination(client, env.student_id, "freezerepeat")
        approver2 = await _login(client, APPROVER2)

        for cycle in (1, 2):
            frozen = await client.post(
                f"/api/v1/school/account-terminations/{term_id}/freeze",
                headers={**approver2, **_idem(f"freezerepeat-freeze-{cycle}")},
                json={"reason": f"第 {cycle} 次冻结"},
            )
            assert frozen.status_code == 200, frozen.text
            assert frozen.json()["status"] == "FROZEN"
            unfrozen = await client.post(
                f"/api/v1/school/account-terminations/{term_id}/unfreeze",
                headers={**approver2, **_idem(f"freezerepeat-unfreeze-{cycle}")},
                json={"reason": f"第 {cycle} 次解冻", "extend_days": 0},
            )
            assert unfrozen.status_code == 200, unfrozen.text
            assert unfrozen.json()["status"] == "RETENTION_READONLY"

        rows = await _rows(
            "select event_type, count(*) as n from account_termination_events "
            "where request_id = :id and event_type in ('frozen', 'unfrozen') "
            "group by event_type",
            id=UUID(term_id),
        )
        counts = {r["event_type"]: r["n"] for r in rows}
        assert counts == {"frozen": 2, "unfrozen": 2}
        frozen_msgs = await _rows(
            "select id from messages where template_code = 'ACCOUNT_TERMINATION_FROZEN'"
        )
        assert len(frozen_msgs) == 2
        unfrozen_msgs = await _rows(
            "select id from messages where template_code = 'ACCOUNT_TERMINATION_UNFROZEN'"
        )
        assert len(unfrozen_msgs) == 2
        assert len(await _audit("school.account_termination.frozen")) == 2
        assert len(await _audit("school.account_termination.unfrozen")) == 2


@pytest.mark.asyncio
async def test_same_actor_same_key_across_two_requests_returns_409(env: TermEnv) -> None:
    """m1 回归：同一操作人并发把同一键用于两个不同申请，冲突方能落拒绝审计并返回 409。"""

    async with _client() as client:
        term_a, _ = await _retained_termination(client, env.student_id, "reuse2a")
        term_b, _ = await _retained_termination(client, env.student_noemail_id, "reuse2b")
        approver2 = await _login(client, APPROVER2)
        frozen_b = await client.post(
            f"/api/v1/school/account-terminations/{term_b}/freeze",
            headers={**approver2, **_idem("reuse2b-freeze")},
            json={"reason": "先冻结 B"},
        )
        assert frozen_b.status_code == 200, frozen_b.text

        first, second = await asyncio.gather(
            client.post(
                f"/api/v1/school/account-terminations/{term_a}/freeze",
                headers={**approver2, **_idem("reuse2-shared")},
                json={"reason": "共享键冻结 A"},
            ),
            client.post(
                f"/api/v1/school/account-terminations/{term_b}/unfreeze",
                headers={**approver2, **_idem("reuse2-shared")},
                json={"reason": "共享键解冻 B"},
            ),
        )
        statuses = sorted([first.status_code, second.status_code])
        assert statuses == [200, 409], (first.text, second.text)
        loser = first if first.status_code == 409 else second
        assert loser.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"
        denied = await _audit("school.account_termination.freeze.denied")
        assert any(
            _meta(d)["code"] == "IDEMPOTENCY_KEY_REUSED"
            and _meta(d)["action"] in ("freeze", "unfreeze")
            for d in denied
        )
        shared_events = await _rows(
            "select count(*) as n from account_termination_events "
            "where idempotency_key = :key and event_type in ('frozen', 'unfrozen')",
            key="reuse2-shared",
        )
        assert shared_events[0]["n"] == 1
