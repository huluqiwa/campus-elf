"""TD-564 / M5-DEL-SAAS 平台复核集成测试（真实 PG + Redis + 租户/平台 RLS 角色）。

覆盖唯一超管提交转 PENDING_SAAS_REVIEW、平台队列权限/跨租/最小字段、平台通过/驳回
副作用、幂等重放与冲突、并发双决定、租户 C/B 端可见性。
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
from sqlalchemy.ext.asyncio import AsyncEngine

from app.main import create_app
from tests.integration.test_account_termination import (
    ADMIN,
    APPROVER1,
    PASSWORD,
    SCHOOL_B,
    STUDENT,
    SUPER1,
    TermEnv,
    _admin_submit,
    _attach_super_admin,
    _audit,
    _execute,
    _idem,
    _login,
    _login_tokens,
    _rows,
    term_env,
)
from tests.support.auth import login_platform, seed_platform_user, seed_tenant_user
from tests.support.db import make_test_engine, upgrade_test_database
from tests.support.dsn import assert_test_database_dsn

pytestmark = [pytest.mark.integration]

PLATFORM_REVIEWER = "saas-reviewer"
PLATFORM_OTHER_REVIEWER = "saas-reviewer-2"
PLATFORM_VIEWER = "platform-viewer"
SUPER_EMAIL = "saas-super@example.test"
BASE = "/api/v1/platform/tenants"


@dataclass(frozen=True)
class SaasEnv:
    term: TermEnv
    reviewer_id: UUID
    other_reviewer_id: UUID


@asynccontextmanager
async def saas_env(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SaasEnv]:
    async with term_env(monkeypatch) as term:
        engine: AsyncEngine = make_test_engine("admin")
        try:
            await seed_platform_user(
                engine,
                account=PLATFORM_REVIEWER,
                permissions=("platform.account_termination.review",),
                email="saas-reviewer@example.test",
            )
            await seed_platform_user(
                engine,
                account=PLATFORM_OTHER_REVIEWER,
                permissions=("platform.account_termination.review",),
            )
            await seed_platform_user(
                engine,
                account=PLATFORM_VIEWER,
                permissions=(
                    "platform.tenant.view",
                    "platform.tenant.review",
                    "platform.message.send",
                ),
            )
            rows = await _rows(
                "select account, id from platform_users where account in (:a, :b) order by account",
                a=PLATFORM_REVIEWER,
                b=PLATFORM_OTHER_REVIEWER,
            )
        finally:
            await engine.dispose()
        ids = {row["account"]: row["id"] for row in rows}
        yield SaasEnv(
            term=term,
            reviewer_id=ids[PLATFORM_REVIEWER],
            other_reviewer_id=ids[PLATFORM_OTHER_REVIEWER],
        )


@pytest.fixture(scope="module")
def migrated_database() -> Iterator[None]:
    admin_url = os.environ.get("TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("TEST_DATABASE_URL 未设置；先启动测试栈并导出 TEST_*")
    assert_test_database_dsn(admin_url)
    upgrade_test_database()
    yield


@pytest.fixture
async def env(migrated_database: None, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SaasEnv]:
    async with saas_env(monkeypatch) as value:
        yield value


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test")


async def _make_unique_super(env: SaasEnv) -> None:
    await _execute(
        "update users set status = 'disabled' where id = :uid", uid=env.term.super_admin2_id
    )
    await _execute(
        "update users set email = :email where id = :uid",
        uid=env.term.super_admin1_id,
        email=SUPER_EMAIL,
    )


async def _platform_login(client: AsyncClient, account: str) -> dict[str, str]:
    return await login_platform(client, account)


def _path(tenant_id: UUID) -> str:
    return f"{BASE}/{tenant_id}/account-terminations"


def _review_path(tenant_id: UUID, term_id: UUID) -> str:
    return f"{_path(tenant_id)}/{term_id}/review"


def _review_body(decision: str, reason: str) -> dict[str, str]:
    return {"decision": decision, "reason": reason}


async def _platform_list(
    client: AsyncClient,
    headers: dict[str, str],
    tenant_id: UUID,
    query: str = "",
) -> Any:
    suffix = f"?{query}" if query else ""
    return await client.get(f"{_path(tenant_id)}{suffix}", headers=headers)


async def _review(
    client: AsyncClient,
    headers: dict[str, str],
    tenant_id: UUID,
    term_id: UUID,
    decision: str,
    reason: str,
    key: str | None,
) -> Any:
    request_headers = dict(headers)
    if key is not None:
        request_headers.update(_idem(key))
    return await client.post(
        _review_path(tenant_id, term_id),
        headers=request_headers,
        json=_review_body(decision, reason),
    )


def _meta_json(row: Any) -> dict[str, Any]:
    value = row["metadata_json"]
    return value if isinstance(value, dict) else json.loads(value)


@pytest.mark.asyncio
async def test_unique_super_admin_platform_approve_full_flow(env: SaasEnv) -> None:
    term = env.term
    async with _client() as client:
        await _make_unique_super(env)
        admin = await _login(client, ADMIN)
        approver = await _login(client, APPROVER1)
        super1_tokens = await _login_tokens(client, SUPER1)
        super1_old = {"Authorization": f"Bearer {super1_tokens['access_token']}"}

        created = await _admin_submit(
            client, admin, term.super_admin1_id, "唯一超管离职", "saas-key-0001"
        )
        assert created.status_code == 201, created.text
        body = created.json()
        term_id = UUID(body["id"])
        assert body["status"] == "PENDING_SAAS_REVIEW"
        assert body["approval_request_id"] is None

        # 本校不生成审批单，审批待办不出现
        assert await _rows("select id from approval_requests") == []
        todo = await client.get("/api/v1/school/approvals/todo", headers=approver)
        assert todo.status_code == 200, todo.text
        assert todo.json()["items"] == []
        duplicate = await _admin_submit(
            client, admin, term.super_admin1_id, "再次提交", "saas-key-0002"
        )
        assert duplicate.status_code == 409
        assert duplicate.json()["detail"]["code"] == "ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS"

        row = (
            await _rows(
                "select status, approved_by, saas_reviewed_by, retention_start_at, "
                "retention_end_at from account_termination_requests where id = :id",
                id=term_id,
            )
        )[0]
        assert row["status"] == "PENDING_SAAS_REVIEW"
        assert row["approved_by"] is None and row["saas_reviewed_by"] is None
        assert row["retention_start_at"] is None and row["retention_end_at"] is None

        submitted_audit = await _audit("school.account_termination.requested")
        assert len(submitted_audit) == 1
        submitted_meta = _meta_json(submitted_audit[0])
        assert submitted_meta["routed_to"] == "saas_review"
        assert submitted_meta["approval_request_id"] is None
        assert submitted_meta["notified"] is True

        submit_msg = await _rows(
            "select m.receiver_id, t.subject, m.content, m.template_code "
            "from messages m join message_threads t on t.id = m.thread_id "
            "where m.template_code = 'ACCOUNT_TERMINATION_REQUESTED'"
        )
        assert len(submit_msg) == 1
        assert submit_msg[0]["receiver_id"] == term.super_admin1_id
        assert "已提交平台复核" in submit_msg[0]["content"]

        # 权限边界：无复核权限平台账号 / 租户账号 403
        viewer = await _platform_login(client, PLATFORM_VIEWER)
        no_perm = await _platform_list(client, viewer, term.tenant_a)
        assert no_perm.status_code == 403
        tenant_call = await _platform_list(client, admin, term.tenant_a)
        assert tenant_call.status_code == 403

        reviewer = await _platform_login(client, PLATFORM_REVIEWER)
        listed = await _platform_list(client, reviewer, term.tenant_a, "status=PENDING_SAAS_REVIEW")
        assert listed.status_code == 200, listed.text
        payload = listed.json()
        assert payload["next_cursor"] is None
        assert len(payload["items"]) == 1
        item = payload["items"][0]
        assert item["id"] == str(term_id)
        assert item["status"] == "PENDING_SAAS_REVIEW"
        assert item["reason"] == "唯一超管离职"
        assert item["subject_user_id"] == str(term.super_admin1_id)
        assert item["saas_review_decision"] is None and item["saas_reviewed_at"] is None
        forbidden_keys = {
            "login_id",
            "email",
            "proof_object_key",
            "proof_id",
            "scope_hash",
            "deletion_scope",
        }
        assert forbidden_keys.isdisjoint(item.keys())
        assert SUPER_EMAIL not in listed.text and SUPER1 not in listed.text

        detail = await client.get(f"{_path(term.tenant_a)}/{term_id}", headers=reviewer)
        assert detail.status_code == 200, detail.text
        detail_body = detail.json()
        assert detail_body["approval_request_id"] is None
        assert [e["event_type"] for e in detail_body["events"]] == ["submitted"]
        assert detail_body["saas_reviewer_account"] is None
        assert forbidden_keys.isdisjoint(detail_body.keys())

        # 非法筛选 422 + 平台拒绝审计（目标租户有效 → 写审计 tenant_id 列，metadata 记目标租户）
        bad_filter = await _platform_list(client, reviewer, term.tenant_a, "status=NOPE")
        assert bad_filter.status_code == 422
        assert bad_filter.json()["detail"]["code"] == "ACCOUNT_TERMINATION_FILTER_INVALID"
        denied_rows = await _rows(
            "select tenant_id, actor_id, result, metadata_json from audit_logs "
            "where action = :a order by sequence asc",
            a="platform.account_termination.review.denied",
        )
        assert any(
            _meta_json(row)["code"] == "ACCOUNT_TERMINATION_FILTER_INVALID"
            and _meta_json(row)["target_tenant_id"] == str(term.tenant_a)
            and row["tenant_id"] == term.tenant_a
            and row["actor_id"] == env.reviewer_id
            for row in denied_rows
        )

        # 缺幂等键 / 空理由 / 超长理由均 422，且申请仍未决
        missing_key = await _review(
            client, reviewer, term.tenant_a, term_id, "approve", "核实材料", None
        )
        assert missing_key.status_code == 422
        assert missing_key.json()["detail"]["code"] == "IDEMPOTENCY_KEY_INVALID"
        blank_reason = await _review(
            client, reviewer, term.tenant_a, term_id, "approve", "   ", "saas-key-0003"
        )
        assert blank_reason.status_code == 422
        assert blank_reason.json()["detail"]["code"] == "ACCOUNT_TERMINATION_REASON_INVALID"
        long_reason = await _review(
            client, reviewer, term.tenant_a, term_id, "approve", "x" * 501, "saas-key-0004"
        )
        assert long_reason.status_code == 422
        assert long_reason.json()["detail"]["code"] == "ACCOUNT_TERMINATION_REASON_INVALID"

        before_user = (
            await _rows(
                "select status, token_version from users where id = :uid",
                uid=term.super_admin1_id,
            )
        )[0]
        users_before = (
            await _rows(
                "select count(*) as c from messages where template_code = "
                "'ACCOUNT_TERMINATION_APPROVED'"
            )
        )[0]["c"]

        approved = await _review(
            client, reviewer, term.tenant_a, term_id, "approve", "核实离职材料", "saas-key-0005"
        )
        assert approved.status_code == 200, approved.text
        result = approved.json()
        assert result["id"] == str(term_id)
        assert result["status"] == "RETENTION_READONLY"
        assert result["decision"] == "approve"
        assert result["replayed"] is False
        assert result["saas_reviewed_at"] is not None

        row = (
            await _rows(
                "select status, approved_by, saas_reviewed_by, saas_reviewed_at, "
                "saas_review_decision, saas_review_reason, saas_review_idempotency_key, "
                "saas_review_hash, retention_start_at, retention_end_at "
                "from account_termination_requests where id = :id",
                id=term_id,
            )
        )[0]
        assert row["status"] == "RETENTION_READONLY"
        assert row["approved_by"] is None
        assert row["saas_reviewed_by"] == env.reviewer_id
        assert row["saas_review_decision"] == "approve"
        assert row["saas_review_reason"] == "核实离职材料"
        assert row["saas_review_idempotency_key"] == "saas-key-0005"
        assert isinstance(row["saas_review_hash"], str) and len(row["saas_review_hash"]) == 64
        start: datetime = row["retention_start_at"]
        end: datetime = row["retention_end_at"]
        assert end - start == timedelta(days=5)

        events = await _rows(
            "select event_type, actor_id, reason from account_termination_events "
            "where request_id = :id order by created_at, event_type",
            id=term_id,
        )
        saas_events = [e for e in events if e["event_type"] == "saas_approved"]
        assert len(saas_events) == 1
        assert saas_events[0]["actor_id"] is None
        assert saas_events[0]["reason"] == "核实离职材料"

        after_user = (
            await _rows(
                "select status, token_version from users where id = :uid",
                uid=term.super_admin1_id,
            )
        )[0]
        assert after_user["status"] == "retention_readonly"
        assert after_user["token_version"] == before_user["token_version"] + 1
        tokens = await _rows(
            "select revoked_at, revoked_reason from refresh_tokens where user_id = :uid",
            uid=term.super_admin1_id,
        )
        assert len(tokens) >= 1
        assert all(
            t["revoked_at"] is not None and t["revoked_reason"] == "account_deleted" for t in tokens
        )

        # 旧 access 401；重新登录只读；写接口 403
        old_me = await client.get("/api/v1/auth/me", headers=super1_old)
        assert old_me.status_code == 401
        new_tokens = await _login_tokens(client, SUPER1)
        readonly_headers = {"Authorization": f"Bearer {new_tokens['access_token']}"}
        me = await client.get("/api/v1/auth/me", headers=readonly_headers)
        assert me.status_code == 200, me.text
        write_attempt = await client.post(
            "/api/v1/campus/account-termination",
            headers={**readonly_headers, **_idem("saas-key-0006")},
            json={},
        )
        assert write_attempt.status_code == 403
        assert write_attempt.headers.get("X-Auth-Error") == "ACCOUNT_RETENTION_READONLY"

        messages = await _rows(
            "select m.id, m.sender_platform_id, m.receiver_id, m.template_code, m.content, "
            "t.channel, t.source_tenant_id, t.created_by, t.created_by_platform_id "
            "from messages m join message_threads t on t.id = m.thread_id "
            "where m.template_code = 'ACCOUNT_TERMINATION_APPROVED'"
        )
        assert len(messages) == users_before + 1
        msg = messages[-1]
        assert msg["sender_platform_id"] == env.reviewer_id
        assert msg["receiver_id"] == term.super_admin1_id
        assert msg["channel"] == "PLATFORM"
        assert msg["source_tenant_id"] is None and msg["created_by"] is None
        assert msg["created_by_platform_id"] == env.reviewer_id
        assert "平台复核" in msg["content"] and "5 天保留期只读" in msg["content"]
        deliveries = await _rows(
            "select channel, status from message_deliveries where message_id = :mid",
            mid=msg["id"],
        )
        assert any(d["channel"] == "EMAIL" for d in deliveries)

        approved_audit = await _audit("platform.account_termination.approved")
        assert len(approved_audit) == 1
        audit_row = approved_audit[0]
        assert audit_row["result"] == "success"
        assert audit_row["actor_id"] == env.reviewer_id
        assert audit_row["resource_id"] == str(term_id)
        ameta = _meta_json(audit_row)
        assert ameta["subject_user_id"] == str(term.super_admin1_id)
        assert ameta["from_status"] == "PENDING_SAAS_REVIEW"
        assert ameta["to_status"] == "RETENTION_READONLY"
        assert ameta["sessions_revoked"] >= 1
        assert ameta["notified"] is True and ameta["message_id"] == str(msg["id"])
        # 审计归属：platform actor + 目标租户 tenant_id
        audit_owner = (
            await _rows(
                "select tenant_id from audit_logs where action = :a",
                a="platform.account_termination.approved",
            )
        )[0]
        assert audit_owner["tenant_id"] == term.tenant_a

        sent_audit = await _audit("platform.message.sent")
        assert any(
            row["actor_id"] == env.reviewer_id and row["resource_id"] == str(msg["id"])
            for row in sent_audit
        )

        # 普通平台发送接口仍只允许 active 收件人，未扩大 TD-569 缺口
        direct_send = await client.post(
            "/api/v1/platform/messages",
            headers={**viewer, **_idem("saas-key-0099")},
            json={
                "tenant_id": str(term.tenant_a),
                "receiver_id": str(term.super_admin1_id),
                "content": "普通平台消息不应发给只读账号",
                "subject": "越界测试",
            },
        )
        assert direct_send.status_code == 409, direct_send.text
        assert direct_send.json()["detail"]["code"] == "MESSAGE_RECIPIENT_UNAVAILABLE"

        # 同键同载荷重放 200，不重复副作用；同键异载荷 409；换键再决定 409
        replay = await _review(
            client, reviewer, term.tenant_a, term_id, "approve", "核实离职材料", "saas-key-0005"
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["replayed"] is True
        assert replay.json()["status"] == "RETENTION_READONLY"
        assert len(await _audit("platform.account_termination.approved")) == 1
        assert len(await _audit("platform.message.sent")) == len(sent_audit)
        assert len(
            await _rows(
                "select id from messages where template_code = 'ACCOUNT_TERMINATION_APPROVED'"
            )
        ) == len(messages)

        different_reason = await _review(
            client, reviewer, term.tenant_a, term_id, "approve", "另一个理由", "saas-key-0005"
        )
        assert different_reason.status_code == 409
        assert different_reason.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"
        different_decision = await _review(
            client, reviewer, term.tenant_a, term_id, "reject", "核实离职材料", "saas-key-0005"
        )
        assert different_decision.status_code == 409
        assert different_decision.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"
        new_key = await _review(
            client, reviewer, term.tenant_a, term_id, "reject", "核实离职材料", "saas-key-0007"
        )
        assert new_key.status_code == 409
        assert new_key.json()["detail"]["code"] == "ACCOUNT_TERMINATION_NOT_PENDING"

        # 详情可见平台复核人/决定/理由与事件
        detail_after = await client.get(f"{_path(term.tenant_a)}/{term_id}", headers=reviewer)
        assert detail_after.status_code == 200, detail_after.text
        dbody = detail_after.json()
        assert dbody["saas_reviewed_by"] == str(env.reviewer_id)
        assert dbody["saas_reviewer_account"] == PLATFORM_REVIEWER
        assert dbody["saas_review_decision"] == "approve"
        assert dbody["saas_review_reason"] == "核实离职材料"
        assert any(e["event_type"] == "saas_approved" for e in dbody["events"])

        denied_after = await _audit("platform.account_termination.review.denied")
        denied_codes = {_meta_json(row)["code"] for row in denied_after}
        assert "IDEMPOTENCY_KEY_REUSED" in denied_codes
        assert "ACCOUNT_TERMINATION_NOT_PENDING" in denied_codes
        assert "IDEMPOTENCY_KEY_INVALID" in denied_codes
        assert "ACCOUNT_TERMINATION_REASON_INVALID" in denied_codes


@pytest.mark.asyncio
async def test_platform_reject_keeps_user_active_and_allows_resubmit(env: SaasEnv) -> None:
    term = env.term
    async with _client() as client:
        await _make_unique_super(env)
        admin = await _login(client, ADMIN)
        super1 = await _login(client, SUPER1)
        before = (
            await _rows(
                "select status, token_version from users where id = :uid",
                uid=term.super_admin1_id,
            )
        )[0]
        tokens_before = await _rows(
            "select count(*) as c from refresh_tokens where user_id = :uid and revoked_at is null",
            uid=term.super_admin1_id,
        )
        created = await _admin_submit(
            client, admin, term.super_admin1_id, "撤权待审", "saas-key-0100"
        )
        assert created.status_code == 201, created.text
        term_id = UUID(created.json()["id"])

        reviewer = await _platform_login(client, PLATFORM_REVIEWER)
        rejected = await _review(
            client, reviewer, term.tenant_a, term_id, "reject", "材料不足", "saas-key-0101"
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["status"] == "REJECTED"
        assert rejected.json()["decision"] == "reject"
        assert rejected.json()["replayed"] is False

        row = (
            await _rows(
                "select status, approved_by, saas_reviewed_by, saas_review_decision, "
                "saas_review_reason, retention_start_at, retention_end_at "
                "from account_termination_requests where id = :id",
                id=term_id,
            )
        )[0]
        assert row["status"] == "REJECTED"
        assert row["approved_by"] is None
        assert row["saas_reviewed_by"] == env.reviewer_id
        assert row["saas_review_decision"] == "reject"
        assert row["saas_review_reason"] == "材料不足"
        assert row["retention_start_at"] is None and row["retention_end_at"] is None

        after = (
            await _rows(
                "select status, token_version from users where id = :uid",
                uid=term.super_admin1_id,
            )
        )[0]
        assert after["status"] == "active"
        assert after["token_version"] == before["token_version"]
        tokens_after = await _rows(
            "select count(*) as c from refresh_tokens where user_id = :uid and revoked_at is null",
            uid=term.super_admin1_id,
        )
        assert tokens_after[0]["c"] == tokens_before[0]["c"]

        events = await _rows(
            "select event_type, actor_id, reason from account_termination_events "
            "where request_id = :id and event_type = 'saas_rejected'",
            id=term_id,
        )
        assert len(events) == 1
        assert events[0]["actor_id"] is None and events[0]["reason"] == "材料不足"
        assert (
            await _rows(
                "select id from account_termination_events "
                "where request_id = :id and event_type = 'saas_approved'",
                id=term_id,
            )
            == []
        )

        messages = await _rows(
            "select m.sender_platform_id, m.receiver_id, m.content from messages m "
            "where m.template_code = 'ACCOUNT_TERMINATION_REJECTED'"
        )
        assert len(messages) == 1
        assert messages[0]["sender_platform_id"] == env.reviewer_id
        assert messages[0]["receiver_id"] == term.super_admin1_id
        assert "平台复核" in messages[0]["content"]

        rejected_audit = await _audit("platform.account_termination.rejected")
        assert len(rejected_audit) == 1
        rmeta = _meta_json(rejected_audit[0])
        assert rmeta["from_status"] == "PENDING_SAAS_REVIEW"
        assert rmeta["to_status"] == "REJECTED"
        assert rmeta["reason"] == "材料不足"
        audit_owner = (
            await _rows(
                "select tenant_id, actor_realm, actor_id from audit_logs where action = :a",
                a="platform.account_termination.rejected",
            )
        )[0]
        assert audit_owner["tenant_id"] == term.tenant_a
        assert audit_owner["actor_realm"] == "platform"
        assert audit_owner["actor_id"] == env.reviewer_id

        # C 端进度可见驳回理由（reject_reason 复用 saas_rejected 事件）；B 端时间线可见平台事件
        my = await client.get("/api/v1/campus/account-termination/me", headers=super1)
        assert my.status_code == 200, my.text
        my_items = my.json()["items"]
        target = next(item for item in my_items if item["id"] == str(term_id))
        assert target["status"] == "REJECTED"
        assert target["reject_reason"] == "材料不足"
        bdetail = await client.get(f"/api/v1/school/account-terminations/{term_id}", headers=admin)
        assert bdetail.status_code == 200, bdetail.text
        b_events = bdetail.json()["events"]
        platform_event = next(e for e in b_events if e["event_type"] == "saas_rejected")
        assert platform_event["actor_id"] is None
        assert platform_event["actor_display_name"] is None
        assert platform_event["reason"] == "材料不足"

        # 驳回后本人可重新提交（仍为唯一超管 → 再次进入平台复核）
        resubmitted = await client.post(
            "/api/v1/campus/account-termination",
            headers={**super1, **_idem("saas-key-0102")},
            json={"reason": "补充材料后重提"},
        )
        assert resubmitted.status_code == 201, resubmitted.text
        rbody = resubmitted.json()
        assert rbody["status"] == "PENDING_SAAS_REVIEW"
        assert rbody["approval_request_id"] is None
        assert rbody["id"] != str(term_id)


@pytest.mark.asyncio
async def test_platform_review_permissions_cross_tenant_and_subject_unavailable(
    env: SaasEnv,
) -> None:
    term = env.term
    async with _client() as client:
        await _make_unique_super(env)
        super1 = await _login(client, SUPER1)
        admin = await _login(client, ADMIN)
        reviewer = await _platform_login(client, PLATFORM_REVIEWER)

        # 本人提交唯一超管：201 PENDING_SAAS_REVIEW，不给本人发“已提交”通知
        submitted = await client.post(
            "/api/v1/campus/account-termination",
            headers={**super1, **_idem("saas-key-0200")},
            json={"reason": "本人申请删除"},
        )
        assert submitted.status_code == 201, submitted.text
        sbody = submitted.json()
        assert sbody["status"] == "PENDING_SAAS_REVIEW"
        assert sbody["approval_request_id"] is None
        term_id = UUID(sbody["id"])
        assert (
            await _rows(
                "select id from messages where template_code = 'ACCOUNT_TERMINATION_REQUESTED'"
            )
            == []
        )
        campus_audit = await _audit("campus.account_termination.requested")
        assert len(campus_audit) == 1
        cmeta = _meta_json(campus_audit[0])
        assert cmeta["routed_to"] == "saas_review"
        assert cmeta["approval_request_id"] is None

        # 跨租/未知租户/非法参数
        other_tenant = await _platform_list(client, reviewer, term.tenant_b)
        assert other_tenant.status_code == 200
        assert other_tenant.json()["items"] == []
        cross_detail = await client.get(f"{_path(term.tenant_b)}/{term_id}", headers=reviewer)
        assert cross_detail.status_code == 404
        assert cross_detail.json()["detail"]["code"] == "ACCOUNT_TERMINATION_NOT_FOUND"
        cross_review = await _review(
            client, reviewer, term.tenant_b, term_id, "approve", "越权尝试", "saas-key-0201"
        )
        assert cross_review.status_code == 404
        assert cross_review.json()["detail"]["code"] == "ACCOUNT_TERMINATION_NOT_FOUND"
        unknown_tenant = uuid4()
        missing_tenant = await _platform_list(client, reviewer, unknown_tenant)
        assert missing_tenant.status_code == 404
        assert missing_tenant.json()["detail"]["code"] == "ACCOUNT_TERMINATION_TENANT_NOT_FOUND"
        missing_bad_filter = await _platform_list(
            client, reviewer, unknown_tenant, "status=NOPE"
        )
        assert missing_bad_filter.status_code == 422
        assert missing_bad_filter.json()["detail"]["code"] == "ACCOUNT_TERMINATION_FILTER_INVALID"
        bad_cursor = await _platform_list(client, reviewer, term.tenant_a, "cursor=not-a-cursor")
        assert bad_cursor.status_code == 422
        assert bad_cursor.json()["detail"]["code"] == "ACCOUNT_TERMINATION_CURSOR_INVALID"
        bad_initiator = await _platform_list(
            client, reviewer, term.tenant_a, "initiator_type=other"
        )
        assert bad_initiator.status_code == 422
        assert bad_initiator.json()["detail"]["code"] == "ACCOUNT_TERMINATION_FILTER_INVALID"
        for bad_limit in ("0", "100"):
            limit_resp = await _platform_list(
                client, reviewer, term.tenant_a, f"limit={bad_limit}"
            )
            assert limit_resp.status_code == 422, limit_resp.text
            assert limit_resp.json()["detail"]["code"] == "ACCOUNT_TERMINATION_LIMIT_INVALID"

        # 目标账号已非 active：平台通过 409，不变更状态、不产生通知/成功审计
        await _execute(
            "update users set status = 'disabled' where id = :uid",
            uid=term.super_admin1_id,
        )
        before_msgs = await _rows("select count(*) as c from messages")
        unavailable = await _review(
            client, reviewer, term.tenant_a, term_id, "approve", "核实通过", "saas-key-0202"
        )
        assert unavailable.status_code == 409
        assert unavailable.json()["detail"]["code"] == "ACCOUNT_TERMINATION_SUBJECT_UNAVAILABLE"
        still = (
            await _rows(
                "select status, saas_reviewed_by from account_termination_requests where id = :id",
                id=term_id,
            )
        )[0]
        assert still["status"] == "PENDING_SAAS_REVIEW"
        assert still["saas_reviewed_by"] is None
        after_msgs = await _rows("select count(*) as c from messages")
        assert after_msgs[0]["c"] == before_msgs[0]["c"]
        assert await _audit("platform.account_termination.approved") == []

        denied = await _rows(
            "select tenant_id, result, metadata_json from audit_logs "
            "where action = :a order by sequence asc",
            a="platform.account_termination.review.denied",
        )
        codes = {_meta_json(row)["code"] for row in denied}
        assert "ACCOUNT_TERMINATION_NOT_FOUND" in codes
        assert "ACCOUNT_TERMINATION_TENANT_NOT_FOUND" in codes
        assert "ACCOUNT_TERMINATION_CURSOR_INVALID" in codes
        assert "ACCOUNT_TERMINATION_FILTER_INVALID" in codes
        assert "ACCOUNT_TERMINATION_LIMIT_INVALID" in codes
        assert "ACCOUNT_TERMINATION_SUBJECT_UNAVAILABLE" in codes
        for row in denied:
            assert row["result"] == "denied"
            meta = _meta_json(row)
            assert isinstance(meta["target_tenant_id"], str)
            assert "decision" in meta
            target_tenant = UUID(meta["target_tenant_id"])
            if meta["code"] == "ACCOUNT_TERMINATION_TENANT_NOT_FOUND":
                assert row["tenant_id"] is None
            elif target_tenant == unknown_tenant:
                # 未知租户即使先因参数非法被拒，审计列也必须是 NULL（不能违反租户外键）
                assert row["tenant_id"] is None
            else:
                assert row["tenant_id"] == target_tenant
        unknown_filter = next(
            row
            for row in denied
            if _meta_json(row)["code"] == "ACCOUNT_TERMINATION_FILTER_INVALID"
            and _meta_json(row)["target_tenant_id"] == str(unknown_tenant)
        )
        assert unknown_filter["tenant_id"] is None
        subject_denied = next(
            row for row in denied if _meta_json(row)["code"] == "ACCOUNT_TERMINATION_SUBJECT_UNAVAILABLE"
        )
        assert _meta_json(subject_denied)["decision"] == "approve"
        assert subject_denied["tenant_id"] == term.tenant_a

        # 非法决定值由服务校验（422 + 拒绝审计，含截断后的决定值）
        illegal_decision = await _review(
            client, reviewer, term.tenant_a, term_id, "maybe", "理由", "saas-key-0203"
        )
        assert illegal_decision.status_code == 422
        assert illegal_decision.json()["detail"]["code"] == "ACCOUNT_TERMINATION_DECISION_INVALID"
        denied_after = await _rows(
            "select tenant_id, metadata_json from audit_logs where action = :a order by sequence asc",
            a="platform.account_termination.review.denied",
        )
        decision_denied = next(
            row
            for row in denied_after
            if _meta_json(row)["code"] == "ACCOUNT_TERMINATION_DECISION_INVALID"
        )
        assert _meta_json(decision_denied)["decision"] == "maybe"
        assert decision_denied["tenant_id"] == term.tenant_a

        # 管理员权限边界：租户管理员不能用平台接口
        assert (await _platform_list(client, admin, term.tenant_a)).status_code == 403


@pytest.mark.asyncio
async def test_platform_concurrent_decisions_single_winner(env: SaasEnv) -> None:
    term = env.term
    async with _client() as client:
        await _make_unique_super(env)
        admin = await _login(client, ADMIN)
        reviewer = await _platform_login(client, PLATFORM_REVIEWER)
        created = await _admin_submit(
            client, admin, term.super_admin1_id, "并发复核", "saas-key-0300"
        )
        assert created.status_code == 201, created.text
        term_id = UUID(created.json()["id"])

        first, second = await asyncio.gather(
            _review(
                client, reviewer, term.tenant_a, term_id, "approve", "通过理由", "saas-key-0301"
            ),
            _review(
                client, reviewer, term.tenant_a, term_id, "reject", "驳回理由", "saas-key-0302"
            ),
        )
        statuses = sorted([first.status_code, second.status_code])
        assert statuses == [200, 409], (first.text, second.text)
        loser = first if first.status_code == 409 else second
        assert loser.json()["detail"]["code"] == "ACCOUNT_TERMINATION_NOT_PENDING"

        rows = await _rows(
            "select status, saas_review_decision from account_termination_requests where id = :id",
            id=term_id,
        )
        final = rows[0]
        assert final["status"] in ("RETENTION_READONLY", "REJECTED")
        assert (final["status"] == "RETENTION_READONLY") == (
            final["saas_review_decision"] == "approve"
        )
        events = await _rows(
            "select event_type from account_termination_events "
            "where request_id = :id and event_type in ('saas_approved', 'saas_rejected')",
            id=term_id,
        )
        assert len(events) == 1
        applied = await _audit("platform.account_termination.approved")
        rejected = await _audit("platform.account_termination.rejected")
        assert len(applied) + len(rejected) == 1

        # 另一个平台复核人不同键决定终局也 409
        other = await _platform_login(client, PLATFORM_OTHER_REVIEWER)
        late = await _review(
            client, other, term.tenant_a, term_id, "approve", "后到决定", "saas-key-0303"
        )
        assert late.status_code == 409
        assert late.json()["detail"]["code"] == "ACCOUNT_TERMINATION_NOT_PENDING"

        # 同一键并发重放只产生一次副作用
        created2 = await _admin_submit(
            client, admin, term.super_admin1_id, "并发重放", "saas-key-0304"
        )
        # 若上一轮是 REJECTED 才允许重新提交；若通过则目标已只读，跳过此段
        if created2.status_code == 201:
            term2 = UUID(created2.json()["id"])
            same_key = "saas-key-0305"
            r1, r2 = await asyncio.gather(
                _review(client, reviewer, term.tenant_a, term2, "approve", "并发放行", same_key),
                _review(client, reviewer, term.tenant_a, term2, "approve", "并发放行", same_key),
            )
            assert sorted([r1.status_code, r2.status_code]) == [200, 200], (r1.text, r2.text)
            flags = sorted([r1.json()["replayed"], r2.json()["replayed"]])
            assert flags == [False, True]
            ev = await _rows(
                "select event_type from account_termination_events "
                "where request_id = :id and event_type = 'saas_approved'",
                id=term2,
            )
            assert len(ev) == 1


@pytest.mark.asyncio
async def test_unique_super_admin_submit_twice_idempotent_replay(env: SaasEnv) -> None:
    term = env.term
    async with _client() as client:
        await _make_unique_super(env)
        admin = await _login(client, ADMIN)
        first = await _admin_submit(
            client, admin, term.super_admin1_id, "幂等申请", "saas-key-0400"
        )
        assert first.status_code == 201, first.text
        replay = await _admin_submit(
            client, admin, term.super_admin1_id, "幂等申请", "saas-key-0400"
        )
        assert replay.status_code == 201, replay.text
        assert replay.json()["id"] == first.json()["id"]
        assert replay.json()["status"] == "PENDING_SAAS_REVIEW"
        reused = await _admin_submit(
            client, admin, term.super_admin1_id, "改了理由", "saas-key-0400"
        )
        assert reused.status_code == 409
        assert reused.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"
        assert (
            await _rows(
                "select count(*) as c from account_termination_requests where subject_user_id = :uid",
                uid=term.super_admin1_id,
            )
        )[0]["c"] == 1

        # 两名超管时（恢复 second）仍走本校审批，不转平台
        await _execute(
            "update users set status = 'active' where id = :uid", uid=term.super_admin2_id
        )
        normal = await _admin_submit(
            client, admin, term.super_admin2_id, "两名超管", "saas-key-0401"
        )
        assert normal.status_code == 201, normal.text
        nbody = normal.json()
        assert nbody["status"] == "PENDING_APPROVAL"
        assert nbody["approval_request_id"] is not None
        approval = (
            await _rows(
                "select id, status from approval_requests where id = :id",
                id=UUID(nbody["approval_request_id"]),
            )
        )[0]
        assert approval["status"] == "PENDING"


@pytest.mark.asyncio
async def test_platform_default_role_permission_and_sensitive_fields(env: SaasEnv) -> None:
    # 迁移后内置平台超管默认持有新码；平台运营/审计不默认持有
    rows = await _rows(
        "select pr.code, p.code as permission from platform_roles pr "
        "join platform_role_permissions prp on prp.platform_role_id = pr.id "
        "join permissions p on p.id = prp.permission_id "
        "where p.code = 'platform.account_termination.review'"
    )
    codes = {row["code"] for row in rows}
    assert "platform_super_admin" in codes
    assert "platform_operator" not in codes
    assert "platform_auditor" not in codes

    # 平台列表默认不返回登录名/邮箱（字符串级检查）；学生邮箱也不出现
    term = env.term
    async with _client() as client:
        admin = await _login(client, ADMIN)
        created = await _admin_submit(
            client, admin, term.student_id, "普通学生仍本校审批", "saas-key-0500"
        )
        assert created.status_code == 201, created.text
        assert created.json()["status"] == "PENDING_APPROVAL"
        reviewer = await _platform_login(client, PLATFORM_REVIEWER)
        listed = await _platform_list(client, reviewer, term.tenant_a)
        assert listed.status_code == 200, listed.text
        text = listed.text
        assert "term-student@example.test" not in text
        assert STUDENT not in text
        item = listed.json()["items"][0]
        assert item["subject_display_name"] == "测试用户"
        assert "approval_request_id" not in item


@pytest.mark.asyncio
async def test_same_reviewer_same_key_cross_tenant_rejected(env: SaasEnv) -> None:
    """幂等键全局唯一：同复核人在 A 租用过的键到 B 租复用 → 409，不改 B 申请。"""

    term = env.term
    engine = make_test_engine("admin")
    try:
        tenant_b, b_super_id = await seed_tenant_user(
            engine,
            school_code=SCHOOL_B,
            login_id="saas-b-super",
            password=PASSWORD,
            user_type="school_admin",
            permissions=("campus.account_termination.request",),
        )
        await _attach_super_admin(engine, tenant_b, b_super_id)
    finally:
        await engine.dispose()
    assert tenant_b == term.tenant_b

    async with _client() as client:
        await _make_unique_super(env)
        admin = await _login(client, ADMIN)
        created_a = await _admin_submit(
            client, admin, term.super_admin1_id, "A 校唯一超管", "saas-key-0600"
        )
        assert created_a.status_code == 201, created_a.text
        term_a_id = UUID(created_a.json()["id"])

        b_super = await _login(client, "saas-b-super", SCHOOL_B)
        created_b = await client.post(
            "/api/v1/campus/account-termination",
            headers={**b_super, **_idem("saas-key-0601")},
            json={"reason": "B 校唯一超管"},
        )
        assert created_b.status_code == 201, created_b.text
        assert created_b.json()["status"] == "PENDING_SAAS_REVIEW"
        term_b_id = UUID(created_b.json()["id"])

        reviewer = await _platform_login(client, PLATFORM_REVIEWER)
        first = await _review(
            client, reviewer, term.tenant_a, term_a_id, "approve", "A 校通过", "saas-key-0602"
        )
        assert first.status_code == 200, first.text

        reused = await _review(
            client, reviewer, term.tenant_b, term_b_id, "approve", "B 校通过", "saas-key-0602"
        )
        assert reused.status_code == 409, reused.text
        assert reused.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"

        b_row = (
            await _rows(
                "select status, saas_reviewed_by, saas_review_decision "
                "from account_termination_requests where id = :id",
                id=term_b_id,
            )
        )[0]
        assert b_row["status"] == "PENDING_SAAS_REVIEW"
        assert b_row["saas_reviewed_by"] is None
        assert b_row["saas_review_decision"] is None
        assert (
            await _rows(
                "select id from account_termination_events where request_id = :id "
                "and event_type in ('saas_approved', 'saas_rejected')",
                id=term_b_id,
            )
            == []
        )

        denied = await _rows(
            "select tenant_id, metadata_json from audit_logs where action = :a order by sequence asc",
            a="platform.account_termination.review.denied",
        )
        cross_denied = [
            row
            for row in denied
            if _meta_json(row)["code"] == "IDEMPOTENCY_KEY_REUSED"
            and _meta_json(row)["target_tenant_id"] == str(term.tenant_b)
        ]
        assert len(cross_denied) == 1
        assert cross_denied[0]["tenant_id"] == term.tenant_b
        assert _meta_json(cross_denied[0])["decision"] == "approve"

        # 再换新键可正常复核 B 校申请
        fresh = await _review(
            client, reviewer, term.tenant_b, term_b_id, "reject", "B 校驳回", "saas-key-0603"
        )
        assert fresh.status_code == 200, fresh.text
        assert fresh.json()["status"] == "REJECTED"
