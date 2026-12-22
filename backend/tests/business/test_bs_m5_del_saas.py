"""M5 BS-33 业务场景：唯一超管账号删除/撤权转 SaaS 平台复核。

Given 学校只有一名 active 校方超管与可发起撤权的管理员；
When 管理员/本人提交 → 平台队列可见且本校无审批单 → 平台超管通过或驳回；
Then 通过后立即进入 5 天只读保留期并可被到期 worker 匿名化；驳回后账号保持可用并可重提。
"""

import json
import os
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from app.termination.expiry import process_account_termination_expiry
from tests.integration.test_account_termination import (
    ADMIN,
    APPROVER1,
    SUPER1,
    _admin_submit,
    _audit,
    _client,
    _execute,
    _idem,
    _login,
    _login_tokens,
    _rows,
)
from tests.integration.test_account_termination_saas_review import (
    PLATFORM_REVIEWER,
    PLATFORM_VIEWER,
    SaasEnv,
    _make_unique_super,
    _meta_json,
    _path,
    _platform_list,
    _platform_login,
    _review,
    saas_env,
)
from tests.support.db import upgrade_test_database
from tests.support.dsn import assert_test_database_dsn

pytestmark = [pytest.mark.business]


@pytest.fixture(scope="module")
def migrated_database() -> Iterator[None]:
    admin_url = os.environ.get("TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("TEST_DATABASE_URL 未设置；先启动测试栈并导出 TEST_*")
    assert_test_database_dsn(admin_url)
    upgrade_test_database()
    yield


@pytest.fixture
async def env(
    migrated_database: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[SaasEnv]:
    monkeypatch.setenv("OBJECT_STORE_DIR", str(tmp_path / "objects"))
    async with saas_env(monkeypatch) as value:
        yield value


@pytest.mark.asyncio
async def test_bs33_unique_super_admin_platform_approve_to_anonymization(
    env: SaasEnv, tmp_path: Path
) -> None:
    term = env.term
    async with _client() as client:
        await _make_unique_super(env)
        super_tokens = await _login_tokens(client, SUPER1)
        old_headers = {"Authorization": f"Bearer {super_tokens['access_token']}"}
        admin = await _login(client, ADMIN)
        approver = await _login(client, APPROVER1)
        reviewer = await _platform_login(client, PLATFORM_REVIEWER)

        created = await _admin_submit(
            client, admin, term.super_admin1_id, "唯一超管离职交接", "bs-saas-key-0001"
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["status"] == "PENDING_SAAS_REVIEW"
        assert body["approval_request_id"] is None
        term_id = UUID(body["id"])

        # 本校审批中心无待办；平台队列可见
        todo = await client.get("/api/v1/school/approvals/todo", headers=approver)
        assert todo.status_code == 200 and todo.json()["items"] == []
        assert await _rows("select id from approval_requests") == []
        queue = await _platform_list(client, reviewer, term.tenant_a, "status=PENDING_SAAS_REVIEW")
        assert queue.status_code == 200, queue.text
        assert [item["id"] for item in queue.json()["items"]] == [str(term_id)]

        approved = await _review(
            client,
            reviewer,
            term.tenant_a,
            term_id,
            "approve",
            "离职材料已核实",
            "bs-saas-key-0002",
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "RETENTION_READONLY"

        # 旧 access 401；重新登录只读；写 403；站内信可见平台消息
        assert (await client.get("/api/v1/auth/me", headers=old_headers)).status_code == 401
        relogin = await _login_tokens(client, SUPER1)
        read_headers = {"Authorization": f"Bearer {relogin['access_token']}"}
        assert (await client.get("/api/v1/auth/me", headers=read_headers)).status_code == 200
        write_attempt = await client.post(
            "/api/v1/campus/account-termination",
            headers={**read_headers, **_idem("bs-saas-key-0003")},
            json={"reason": "只读期间再提交"},
        )
        assert write_attempt.status_code == 403
        assert write_attempt.headers.get("X-Auth-Error") == "ACCOUNT_RETENTION_READONLY"

        my = await client.get("/api/v1/campus/account-termination/me", headers=read_headers)
        assert my.status_code == 200, my.text
        assert my.json()["items"][0]["status"] == "RETENTION_READONLY"
        msg = (
            await _rows(
                "select m.sender_platform_id, m.receiver_id, m.content "
                "from messages m join message_threads t on t.id = m.thread_id "
                "where m.template_code = 'ACCOUNT_TERMINATION_APPROVED'"
                " and t.channel = 'PLATFORM'"
            )
        )[0]
        assert msg["sender_platform_id"] == env.reviewer_id
        assert msg["receiver_id"] == term.super_admin1_id
        assert "平台复核" in msg["content"] and "5 天保留期只读" in msg["content"]

        detail = await client.get(f"/api/v1/school/account-terminations/{term_id}", headers=admin)
        assert detail.status_code == 200, detail.text
        events = detail.json()["events"]
        saas_event = next(e for e in events if e["event_type"] == "saas_approved")
        assert saas_event["actor_id"] is None and saas_event["reason"] == "离职材料已核实"
        # 租户侧不暴露平台复核人身份
        assert "saas_reviewer_account" not in detail.json()
        pdetail = await client.get(f"{_path(term.tenant_a)}/{term_id}", headers=reviewer)
        assert pdetail.status_code == 200, pdetail.text
        assert pdetail.json()["saas_review_decision"] == "approve"
        assert pdetail.json()["saas_review_reason"] == "离职材料已核实"

        row = (
            await _rows(
                "select status, retention_start_at, retention_end_at, approved_by, "
                "saas_reviewed_by from account_termination_requests where id = :id",
                id=term_id,
            )
        )[0]
        assert row["status"] == "RETENTION_READONLY"
        assert row["approved_by"] is None and row["saas_reviewed_by"] == env.reviewer_id
        assert row["retention_end_at"] - row["retention_start_at"] == timedelta(days=5)

        # 调整保留期已到期，由既有到期 worker 生成删除证明并匿名化
        await _execute(
            "update account_termination_requests "
            "set retention_start_at = now() - interval '6 days', "
            "retention_end_at = now() - interval '1 day' where id = :id",
            id=term_id,
        )
        result = await process_account_termination_expiry({})
        assert result["processed"] == 1
        assert result["failed"] == 0
        assert result["skipped"] == 0
        assert (await client.get("/api/v1/auth/me", headers=read_headers)).status_code == 401

    final = (
        await _rows(
            "select status, proof_id, deletion_scope_json "
            "from account_termination_requests where id = :id",
            id=term_id,
        )
    )[0]
    assert final["status"] == "ANONYMIZED" and final["proof_id"] is not None
    scope = final["deletion_scope_json"]
    if isinstance(scope, str):
        scope = json.loads(scope)
    assert scope["counts"]["users_anonymized"] == 1
    user = (
        await _rows(
            "select status, login_id, email from users where id = :id", id=term.super_admin1_id
        )
    )[0]
    assert user["status"] == "deleted"
    assert user["login_id"] == f"anon-{term.super_admin1_id}"
    assert user["email"] is None
    proof = (
        await _rows(
            "select evidence_object_key, scope_hash from deletion_proofs where id = :id",
            id=final["proof_id"],
        )
    )[0]
    assert (tmp_path / "objects" / proof["evidence_object_key"]).is_file()
    anon_audit = await _audit("school.account_termination.anonymized")
    meta: dict[str, Any] = _meta_json(anon_audit[0])
    assert anon_audit[0]["resource_id"] == str(term_id)
    assert meta["scope_hash"] == proof["scope_hash"]
    assert meta["final_user_status"] == "deleted" and meta["counts"]["users_anonymized"] == 1


@pytest.mark.asyncio
async def test_bs33_platform_reject_active_user_resubmits_and_tenant_isolated(
    env: SaasEnv,
) -> None:
    term = env.term
    async with _client() as client:
        await _make_unique_super(env)
        admin = await _login(client, ADMIN)
        approver = await _login(client, APPROVER1)
        super1 = await _login(client, SUPER1)
        reviewer = await _platform_login(client, PLATFORM_REVIEWER)

        created = await _admin_submit(
            client, admin, term.super_admin1_id, "撤权材料待核", "bs-saas-key-0101"
        )
        assert created.status_code == 201, created.text
        term_id = UUID(created.json()["id"])

        # 本校无待办；租户账号与无复核权限平台账号都不能调用平台接口
        todo = await client.get("/api/v1/school/approvals/todo", headers=approver)
        assert todo.status_code == 200 and todo.json()["items"] == []
        assert (await _platform_list(client, super1, term.tenant_a)).status_code == 403
        assert (await _platform_list(client, admin, term.tenant_a)).status_code == 403
        viewer = await _platform_login(client, PLATFORM_VIEWER)
        assert (await _platform_list(client, viewer, term.tenant_a)).status_code == 403

        rejected = await _review(
            client,
            reviewer,
            term.tenant_a,
            term_id,
            "reject",
            "材料不完整，请补充后重提",
            "bs-saas-key-0102",
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["status"] == "REJECTED"

        # 用户保持 active：可登录、C 端可见平台驳回理由、可重新提交
        me = await client.get("/api/v1/auth/me", headers=super1)
        assert me.status_code == 200, me.text
        user_status = (
            await _rows("select status from users where id = :uid", uid=term.super_admin1_id)
        )[0]["status"]
        assert user_status == "active"
        my = await client.get("/api/v1/campus/account-termination/me", headers=super1)
        assert my.status_code == 200, my.text
        target = next(item for item in my.json()["items"] if item["id"] == str(term_id))
        assert target["status"] == "REJECTED"
        assert target["reject_reason"] == "材料不完整，请补充后重提"

        resubmitted = await client.post(
            "/api/v1/campus/account-termination",
            headers={**super1, **_idem("bs-saas-key-0103")},
            json={"reason": "已补充材料"},
        )
        assert resubmitted.status_code == 201, resubmitted.text
        assert resubmitted.json()["status"] == "PENDING_SAAS_REVIEW"
        assert resubmitted.json()["approval_request_id"] is None

        rejected_audit = await _audit("platform.account_termination.rejected")
        assert len(rejected_audit) == 1
        meta = _meta_json(rejected_audit[0])
        assert meta["reason"] == "材料不完整，请补充后重提"
        assert meta["from_status"] == "PENDING_SAAS_REVIEW"
        assert meta["to_status"] == "REJECTED"

        # 平台详情仍按 tenant_id 访问；另一租户不可见
        other = await client.get(f"{_path(term.tenant_b)}/{term_id}", headers=reviewer)
        assert other.status_code == 404
        assert other.json()["detail"]["code"] == "ACCOUNT_TERMINATION_NOT_FOUND"
