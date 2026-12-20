"""M5 BS-M5-DEL 业务场景：账号撤权/删除申请到 5 天只读保留期与驳回恢复链路。

Given 学校 A 的管理员、持终止审批权限的审批人与目标学生；
When 管理员发起撤权申请 → 被处理人收到站内信 → 审批人通过；
Then 旧会话立即失效、重新登录只能只读查看、写请求 403 并留痕、审计链完整、保留期 5 天。
再见自助删除被驳回链路：账号保持 active，可继续正常读写。
"""

import json
import os
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from app.termination.expiry import anon_subject_no, process_account_termination_expiry
from tests.integration.test_account_termination import (
    ADMIN,
    APPROVER1,
    APPROVER2,
    B_STUDENT,
    STUDENT,
    TermEnv,
    _admin_submit,
    _audit,
    _client,
    _execute,
    _idem,
    _login,
    _login_tokens,
    _meta,
    _rows,
    term_env,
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
) -> AsyncIterator[TermEnv]:
    monkeypatch.setenv("OBJECT_STORE_DIR", str(tmp_path / "objects"))
    async with term_env(monkeypatch) as value:
        yield value


@pytest.mark.asyncio
async def test_bs_m5_del_admin_termination_to_readonly_retention(env: TermEnv) -> None:
    async with _client() as client:
        student_tokens = await _login_tokens(client, STUDENT)
        old_headers = {"Authorization": f"Bearer {student_tokens['access_token']}"}
        admin = await _login(client, ADMIN)
        approver1 = await _login(client, APPROVER1)

        created = await _admin_submit(
            client, admin, env.student_id, "违规撤权演练", "bs-del-key-0001"
        )
        assert created.status_code == 201, created.text
        term_id = created.json()["id"]
        approval_id = created.json()["approval_request_id"]

        inbox = await client.get("/api/v1/campus/messages", headers=old_headers)
        assert inbox.status_code == 200, inbox.text
        assert "账号删除/撤权申请通知" in inbox.text

        approved = await client.post(
            f"/api/v1/school/approvals/{approval_id}/approve",
            headers={**approver1, **_idem("bs-del-key-0002")},
            json={"reason": "同意"},
        )
        assert approved.status_code == 200, approved.text

        stale = await client.get("/api/v1/auth/me", headers=old_headers)
        assert stale.status_code == 401

        re_login = await _login_tokens(client, STUDENT)
        read_headers = {"Authorization": f"Bearer {re_login['access_token']}"}
        me = await client.get("/api/v1/auth/me", headers=read_headers)
        assert me.status_code == 200
        blocked = await client.post(
            "/api/v1/campus/account-termination",
            headers={**read_headers, **_idem("bs-del-key-0003")},
            json={"reason": "保留期再写"},
        )
        assert blocked.status_code == 403
        assert blocked.headers.get("X-Auth-Error") == "ACCOUNT_RETENTION_READONLY"

        term = (
            await _rows(
                "select status, retention_start_at, retention_end_at "
                "from account_termination_requests where id = :id",
                id=UUID(term_id),
            )
        )[0]
        assert term["status"] == "RETENTION_READONLY"
        assert term["retention_end_at"] - term["retention_start_at"] == timedelta(days=5)

        actions = {
            row["action"]
            for row in await _rows(
                "select action from audit_logs where action = any(:names)",
                names=[
                    "school.account_termination.requested",
                    "school.account_termination.approved",
                    "auth.account_retention_readonly.denied",
                ],
            )
        }
        assert {
            "school.account_termination.requested",
            "school.account_termination.approved",
            "auth.account_retention_readonly.denied",
        } <= actions
        approved_audit = (await _audit("school.account_termination.approved"))[0]
        meta: dict[str, Any] = _meta(approved_audit)
        assert meta["subject_user_id"] == str(env.student_id)
        assert meta["notified"] is True and meta["sessions_revoked"] >= 1


@pytest.mark.asyncio
async def test_bs_m5_del_self_delete_rejected_account_stays_active(env: TermEnv) -> None:
    async with _client() as client:
        student = await _login(client, STUDENT)
        approver1 = await _login(client, APPROVER1)

        submitted = await client.post(
            "/api/v1/campus/account-termination",
            headers={**student, **_idem("bs-del-key-0004")},
            json={"reason": "想注销"},
        )
        assert submitted.status_code == 201, submitted.text
        approval_id = submitted.json()["approval_request_id"]

        rejected = await client.post(
            f"/api/v1/school/approvals/{approval_id}/reject",
            headers={**approver1, **_idem("bs-del-key-0005")},
            json={"reason": "账号仍有借阅与课程记录，暂不删除"},
        )
        assert rejected.status_code == 200, rejected.text

        me = await client.get("/api/v1/auth/me", headers=student)
        assert me.status_code == 200
        user = (
            await _rows("select status from users where id = :id", id=env.student_id)
        )[0]
        assert user["status"] == "active"
        resubmit = await client.post(
            "/api/v1/campus/account-termination",
            headers={**student, **_idem("bs-del-key-0006")},
            json={"reason": "整理完资料后再次申请"},
        )
        assert resubmit.status_code == 201, resubmit.text

@pytest.mark.asyncio
async def test_bs_m5_del_appeal_maintain_freeze_and_extend(env: TermEnv) -> None:
    """BS-32/33：保留期只读 → 申诉 → 维持 → 冻结 → 复核延长 → 恢复只读倒计时。"""

    async with _client() as client:
        student_tokens = await _login_tokens(client, STUDENT)
        old_headers = {"Authorization": f"Bearer {student_tokens['access_token']}"}
        admin = await _login(client, ADMIN)
        approver1 = await _login(client, APPROVER1)
        approver2 = await _login(client, APPROVER2)

        created = await _admin_submit(
            client, admin, env.student_id, "撤权演练（含申诉）", "bs-del04-key-0001"
        )
        assert created.status_code == 201, created.text
        term_id = created.json()["id"]
        approval_id = created.json()["approval_request_id"]
        approved = await client.post(
            f"/api/v1/school/approvals/{approval_id}/approve",
            headers={**approver1, **_idem("bs-del04-key-0002")},
            json={"reason": "同意"},
        )
        assert approved.status_code == 200, approved.text
        assert (await client.get("/api/v1/auth/me", headers=old_headers)).status_code == 401

        re_login = await _login_tokens(client, STUDENT)
        read_headers = {"Authorization": f"Bearer {re_login['access_token']}"}
        original = (
            await _rows(
                "select retention_end_at, approved_by from account_termination_requests where id = :id",
                id=UUID(term_id),
            )
        )[0]

        appealed = await client.post(
            "/api/v1/campus/account-termination/appeal",
            headers={**read_headers, **_idem("bs-del04-key-0003")},
            json={"reason": "希望核对事实"},
        )
        assert appealed.status_code == 200, appealed.text
        assert appealed.json()["status"] == "APPEALED"
        admin_msg = await _rows(
            "select m.receiver_id, t.subject from messages m "
            "join message_threads t on t.id = m.thread_id "
            "where m.template_code = 'ACCOUNT_TERMINATION_APPEALED_ADMIN'"
        )
        assert len(admin_msg) == 1 and admin_msg[0]["receiver_id"] == env.approver2_id

        maintained = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/appeal-review",
            headers={**approver2, **_idem("bs-del04-key-0004")},
            json={"decision": "maintain", "reason": "复核后维持"},
        )
        assert maintained.status_code == 200, maintained.text
        assert maintained.json()["status"] == "RETENTION_READONLY"
        after_maintain = (
            await _rows(
                "select retention_end_at from account_termination_requests where id = :id",
                id=UUID(term_id),
            )
        )[0]
        assert after_maintain["retention_end_at"] >= original["retention_end_at"]

        frozen = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/freeze",
            headers={**approver2, **_idem("bs-del04-key-0005")},
            json={"reason": "人工复核材料"},
        )
        assert frozen.status_code == 200, frozen.text
        assert frozen.json()["status"] == "FROZEN"
        await _execute(
            "update account_termination_requests set freeze_started_at = now() - interval '1 day' "
            "where id = :id",
            id=UUID(term_id),
        )
        unfrozen = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/unfreeze",
            headers={**approver2, **_idem("bs-del04-key-0006")},
            json={"reason": "复核完成，延长一天", "extend_days": 1},
        )
        assert unfrozen.status_code == 200, unfrozen.text
        assert unfrozen.json()["status"] == "RETENTION_READONLY"

        term = (
            await _rows(
                "select status, appeal_submitted_at, freeze_started_at, freeze_reason, "
                "retention_end_at from account_termination_requests where id = :id",
                id=UUID(term_id),
            )
        )[0]
        assert term["status"] == "RETENTION_READONLY"
        assert term["appeal_submitted_at"] is None
        assert term["freeze_started_at"] is None and term["freeze_reason"] is None
        assert term["retention_end_at"] >= after_maintain["retention_end_at"] + timedelta(days=2)
        user = (
            await _rows("select status from users where id = :id", id=env.student_id)
        )[0]
        assert user["status"] == "retention_readonly"

        events = await _rows(
            "select event_type from account_termination_events where request_id = :id "
            "order by created_at asc",
            id=UUID(term_id),
        )
        assert [e["event_type"] for e in events] == [
            "submitted",
            "approved",
            "appealed",
            "appeal_maintained",
            "frozen",
            "unfrozen",
        ]
        for action in (
            "school.account_termination.approved",
            "campus.account_termination.appealed",
            "school.account_termination.appeal_maintained",
            "school.account_termination.frozen",
            "school.account_termination.unfrozen",
        ):
            assert len(await _audit(action)) == 1
        assert len(await _audit("school.account_termination.approved")) == 1
        assert _meta((await _audit("school.account_termination.approved"))[0])["subject_user_id"] == (
            str(env.student_id)
        )

        blocked = await client.post(
            "/api/v1/campus/account-termination",
            headers={**read_headers, **_idem("bs-del04-key-0007")},
            json={"reason": "仍处保留期"},
        )
        assert blocked.status_code == 403
        assert blocked.headers.get("X-Auth-Error") == "ACCOUNT_RETENTION_READONLY"


@pytest.mark.asyncio
async def test_bs_m5_del_appeal_revoke_restores_active(env: TermEnv) -> None:
    """BS-34：保留期申诉被撤销 → 申请 REJECTED、账号恢复 ACTIVE、旧只读会话失效、可正常写。"""

    async with _client() as client:
        admin = await _login(client, ADMIN)
        approver1 = await _login(client, APPROVER1)
        approver2 = await _login(client, APPROVER2)
        created = await _admin_submit(
            client, admin, env.student_id, "误撤权演练", "bs-del04-key-0011"
        )
        assert created.status_code == 201, created.text
        term_id = created.json()["id"]
        approval_id = created.json()["approval_request_id"]
        approved = await client.post(
            f"/api/v1/school/approvals/{approval_id}/approve",
            headers={**approver1, **_idem("bs-del04-key-0012")},
            json={"reason": "同意"},
        )
        assert approved.status_code == 200, approved.text

        re_login = await _login_tokens(client, STUDENT)
        read_headers = {"Authorization": f"Bearer {re_login['access_token']}"}
        appealed = await client.post(
            "/api/v1/campus/account-termination/appeal",
            headers={**read_headers, **_idem("bs-del04-key-0013")},
            json={"reason": "本人未违规"},
        )
        assert appealed.status_code == 200, appealed.text
        revoked = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/appeal-review",
            headers={**approver2, **_idem("bs-del04-key-0014")},
            json={"decision": "revoke", "reason": "确认系误操作，恢复账号"},
        )
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["status"] == "REJECTED"

        stale = await client.get("/api/v1/auth/me", headers=read_headers)
        assert stale.status_code == 401
        active_headers = await _login(client, STUDENT)
        me = await client.get("/api/v1/auth/me", headers=active_headers)
        assert me.status_code == 200 and me.json()["user_id"] == str(env.student_id)
        active_user = (
            await _rows("select status from users where id = :id", id=env.student_id)
        )[0]
        assert active_user["status"] == "active"
        write_ok = await client.post(
            "/api/v1/campus/account-termination",
            headers={**active_headers, **_idem("bs-del04-key-0015")},
            json={"reason": "恢复后重新发起"},
        )
        assert write_ok.status_code == 201, write_ok.text

        term = (
            await _rows(
                "select status, appeal_submitted_at from account_termination_requests where id = :id",
                id=UUID(term_id),
            )
        )[0]
        assert term["status"] == "REJECTED" and term["appeal_submitted_at"] is None
        events = await _rows(
            "select event_type from account_termination_events where request_id = :id "
            "order by created_at asc",
            id=UUID(term_id),
        )
        assert [e["event_type"] for e in events] == [
            "submitted",
            "approved",
            "appealed",
            "appeal_revoked",
        ]
        assert len(await _audit("school.account_termination.appeal_revoked")) == 1
        msgs = await _rows(
            "select receiver_id from messages where template_code = 'ACCOUNT_TERMINATION_APPEAL_REVOKED'"
        )
        assert [m["receiver_id"] for m in msgs] == [env.student_id]


@pytest.mark.asyncio
async def test_bs_m5_del_expiry_worker_anonymizes_proves_and_isolates_tenant(
    env: TermEnv, tmp_path: Path
) -> None:
    """BS-30/31/32/38：撤权到只读 → 到期调 cron → 匿名化/删除证明/审计/登录拒绝，租户 B 不受影响。"""

    async with _client() as client:
        old_tokens = await _login_tokens(client, STUDENT)
        old_headers = {"Authorization": f"Bearer {old_tokens['access_token']}"}
        admin = await _login(client, ADMIN)
        approver1 = await _login(client, APPROVER1)

        created = await _admin_submit(
            client, admin, env.student_id, "毕业离校账号清理", "bs-del05-key-0001"
        )
        assert created.status_code == 201, created.text
        term_id = created.json()["id"]
        approval_id = created.json()["approval_request_id"]
        approved = await client.post(
            f"/api/v1/school/approvals/{approval_id}/approve",
            headers={**approver1, **_idem("bs-del05-key-0002")},
            json={"reason": "同意"},
        )
        assert approved.status_code == 200, approved.text
        assert (await client.get("/api/v1/auth/me", headers=old_headers)).status_code == 401

        readonly = await _login_tokens(client, STUDENT)
        read_headers = {"Authorization": f"Bearer {readonly['access_token']}"}
        assert (await client.get("/api/v1/auth/me", headers=read_headers)).status_code == 200

        # 到期 worker（cron 入口按配置构造本地对象存储）
        await _execute(
            "update account_termination_requests "
            "set retention_start_at = now() - interval '6 days', "
            "retention_end_at = now() - interval '1 day' where id = :id",
            id=UUID(term_id),
        )
        result = await process_account_termination_expiry({})
        assert result["processed"] == 1
        assert result["skipped"] == 0 and result["failed"] == 0
        assert result["candidates"] == 1 and result["tenants"] >= 2

        # 旧会话/刷新令牌/旧登录名全部失效
        assert (await client.get("/api/v1/auth/me", headers=read_headers)).status_code == 401
        refreshed = await client.post(
            "/api/v1/auth/refresh", json={"refresh_token": readonly["refresh_token"]}
        )
        assert refreshed.status_code == 401
        login_again = await client.post(
            "/api/v1/auth/login",
            json={
                "realm": "tenant",
                "school_code": "SCH-TERM-A",
                "login_id": STUDENT,
                "password": "CorrectHorseBatteryStaple1!",
            },
        )
        assert login_again.status_code == 401

    anon_no = anon_subject_no(env.student_id)
    user = (await _rows("select * from users where id = :id", id=env.student_id))[0]
    assert user["status"] == "deleted"
    assert user["login_id"] == f"anon-{env.student_id}"
    assert user["display_name"] is None and user["email"] is None
    assert user["password_hash"] == f"!deleted-{env.student_id}"

    request = (
        await _rows(
            "select status, proof_id, deletion_scope_json "
            "from account_termination_requests where id = :id",
            id=UUID(term_id),
        )
    )[0]
    assert request["status"] == "ANONYMIZED" and request["proof_id"] is not None
    scope = request["deletion_scope_json"]
    if isinstance(scope, str):
        scope = json.loads(scope)
    assert scope["policy"] == "A5" and scope["schema_version"] == 1
    assert scope["counts"]["users_anonymized"] == 1

    proof = (
        await _rows(
            "select * from deletion_proofs where request_id = :rid", rid=UUID(term_id)
        )
    )[0]
    assert proof["id"] == request["proof_id"]
    assert len(proof["scope_hash"]) == 64
    assert proof["backup_expiry_at"] - proof["generated_at"] == timedelta(days=180)
    evidence_path = tmp_path / "objects" / proof["evidence_object_key"]
    assert evidence_path.is_file()
    raw = evidence_path.read_text(encoding="utf-8")
    evidence = json.loads(raw)
    assert evidence["scope_hash"] == proof["scope_hash"]
    assert evidence["request_id"] == term_id
    assert evidence["tenant_id"] == str(env.tenant_a)
    for forbidden in (STUDENT, "term-student@example.test", "测试用户", "毕业离校"):
        assert forbidden not in raw

    approval = (
        await _rows(
            "select payload_json from approval_requests where id = :id",
            id=UUID(approval_id),
        )
    )[0]
    payload = approval["payload_json"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    assert payload["subject_login_id"] == anon_no
    assert payload["subject_display_name"] == "已注销用户"
    assert "reason" not in payload

    events = await _rows(
        "select event_type, actor_id from account_termination_events "
        "where request_id = :id order by created_at",
        id=UUID(term_id),
    )
    assert events[-1]["event_type"] == "anonymized" and events[-1]["actor_id"] is None
    audits = await _audit("school.account_termination.anonymized")
    assert len(audits) == 1
    meta: dict[str, Any] = _meta(audits[0])
    assert meta["proof_id"] == str(proof["id"])
    assert meta["scope_hash"] == proof["scope_hash"]
    assert meta["final_user_status"] == "deleted"
    assert meta["notified"] is False

    # 租户 B 的账号与证明表完全不受影响
    b_user = (
        await _rows(
            "select status, login_id from users where tenant_id = :tid and login_id = :login",
            tid=env.tenant_b,
            login=B_STUDENT,
        )
    )[0]
    assert b_user["status"] == "active"
    assert (
        await _rows("select count(*) as n from deletion_proofs where tenant_id = :tid", tid=env.tenant_b)
    )[0]["n"] == 0
    assert (
        await _rows(
            "select count(*) as n from audit_logs "
            "where action = 'school.account_termination.anonymized' "
            "and tenant_id = :tid",
            tid=env.tenant_b,
        )
    )[0]["n"] == 0
