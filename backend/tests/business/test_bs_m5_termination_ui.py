"""M5-DEL-UI 业务场景：账号删除/撤权 C 端进度、B 端时间线与审批/申诉/冻结联动（TD-567）。

Given 学校管理员/审批人/学生与既有终止后端链路；
When 管理员发起→审批通过→学生只读进度查询→申诉→复核/冻结/解冻；
Then C 端仅见本人最小进度字段，B 端列表/详情可见完整时间线与内部理由，状态、审计、事件与既有业务一致。
"""

import os
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from httpx import AsyncClient

from tests.integration.test_account_termination import (
    ADMIN,
    APPROVER1,
    APPROVER2,
    STUDENT,
    TermEnv,
    _admin_submit,
    _client,
    _execute,
    _idem,
    _login,
    _login_tokens,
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


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


async def _prepare_readonly(
    client: AsyncClient,
    env: TermEnv,
    *,
    submit_key: str,
    approve_key: str,
    reason: str,
) -> tuple[str, dict[str, str]]:
    admin = await _login(client, ADMIN)
    approver = await _login(client, APPROVER1)
    created = await _admin_submit(client, admin, env.student_id, reason, submit_key)
    assert created.status_code == 201, created.text
    term_id = created.json()["id"]
    approval_id = created.json()["approval_request_id"]
    approved = await client.post(
        f"/api/v1/school/approvals/{approval_id}/approve",
        headers={**approver, **_idem(approve_key)},
        json={"reason": "同意"},
    )
    assert approved.status_code == 200, approved.text
    tokens = await _login_tokens(client, STUDENT)
    read_headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    return term_id, read_headers


@pytest.mark.asyncio
async def test_bs_m5_del_ui_progress_appeal_review_and_revoked(env: TermEnv) -> None:
    async with _client() as client:
        term_id, read_headers = await _prepare_readonly(
            client,
            env,
            submit_key="bs-del-ui-key-0001",
            approve_key="bs-del-ui-key-0002",
            reason="违规撤权演练",
        )
        admin = await _login(client, ADMIN)
        approver2 = await _login(client, APPROVER2)
        db_row = (
            await _rows(
                "select status, retention_end_at from account_termination_requests where id = :id",
                id=UUID(term_id),
            )
        )[0]
        assert db_row["status"] == "RETENTION_READONLY"

        # C 端进度：只读账号可 GET，状态/保留期截止与 DB 一致，事件仅类型+时间
        progress = await client.get(
            "/api/v1/campus/account-termination/me", headers=read_headers
        )
        assert progress.status_code == 200, progress.text
        item = progress.json()["items"][0]
        assert item["status"] == "RETENTION_READONLY"
        assert _dt(item["retention_end_at"]) == db_row["retention_end_at"]
        assert [event["event_type"] for event in item["events"]] == ["submitted", "approved"]
        assert set(item["events"][0]) == {"event_type", "created_at"}
        for forbidden_field in ("requested_by", "reason", "freeze_reason", "approval_request_id"):
            assert forbidden_field not in item
        assert "违规撤权演练" not in progress.text
        assert "term-admin" not in progress.text

        appealed = await client.post(
            "/api/v1/campus/account-termination/appeal",
            headers={**read_headers, **_idem("bs-del-ui-key-0003")},
            json={"reason": "希望核对事实"},
        )
        assert appealed.status_code == 200, appealed.text
        assert appealed.json()["status"] == "APPEALED"

        # B 端列表/详情：管理员按状态筛选可见，时间线带操作人显示名与理由
        filtered = await client.get(
            "/api/v1/school/account-terminations?status=APPEALED", headers=admin
        )
        assert filtered.status_code == 200, filtered.text
        assert [row["id"] for row in filtered.json()["items"]] == [term_id]

        detail = await client.get(
            f"/api/v1/school/account-terminations/{term_id}", headers=approver2
        )
        assert detail.status_code == 200, detail.text
        detail_body = detail.json()
        assert detail_body["status"] == "APPEALED"
        assert detail_body["reason"] == "违规撤权演练"
        assert detail_body["requested_by_display_name"] == "测试用户"
        assert detail_body["subject_display_name"] == "测试用户"
        assert detail_body["proof_generated_at"] is None
        assert [event["event_type"] for event in detail_body["events"]] == [
            "submitted",
            "approved",
            "appealed",
        ]
        assert detail_body["events"][-1]["actor_display_name"] == "测试用户"
        assert detail_body["events"][-1]["reason"] == "希望核对事实"
        assert "evidence_object_key" not in detail.text
        assert "scope_hash" not in detail.text

        # 申诉复核撤销：账号恢复 active，申请转 REJECTED，事件追加 appeal_revoked
        revoked = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/appeal-review",
            headers={**approver2, **_idem("bs-del-ui-key-0004")},
            json={"decision": "revoke", "reason": "核验属误操作，恢复账号"},
        )
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["status"] == "REJECTED"
        user_row = (
            await _rows("select status from users where id = :id", id=env.student_id)
        )[0]
        assert user_row["status"] == "active"
        active_tokens = await _login_tokens(client, STUDENT)
        active_headers = {"Authorization": f"Bearer {active_tokens['access_token']}"}
        assert (await client.get("/api/v1/auth/me", headers=active_headers)).status_code == 200
        after = await client.get("/api/v1/campus/account-termination/me", headers=active_headers)
        assert after.status_code == 200, after.text
        after_item = after.json()["items"][0]
        assert after_item["status"] == "REJECTED"
        assert [event["event_type"] for event in after_item["events"]] == [
            "submitted",
            "approved",
            "appealed",
            "appeal_revoked",
        ]


@pytest.mark.asyncio
async def test_bs_m5_del_ui_freeze_unfreeze_visibility(env: TermEnv) -> None:
    async with _client() as client:
        term_id, read_headers = await _prepare_readonly(
            client,
            env,
            submit_key="bs-del-ui-key-0010",
            approve_key="bs-del-ui-key-0011",
            reason="需人工核查的撤权",
        )
        approver1 = await _login(client, APPROVER1)
        approver2 = await _login(client, APPROVER2)
        original = (
            await _rows(
                "select retention_end_at from account_termination_requests where id = :id",
                id=UUID(term_id),
            )
        )[0]["retention_end_at"]

        frozen = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/freeze",
            headers={**approver1, **_idem("bs-del-ui-key-0012")},
            json={"reason": "内部核查：疑似误操作"},
        )
        assert frozen.status_code == 200, frozen.text
        assert frozen.json()["status"] == "FROZEN"

        # C 端能看到 FROZEN 状态与冻结起点，但看不到内部冻结理由和操作人
        progress = await client.get(
            "/api/v1/campus/account-termination/me", headers=read_headers
        )
        assert progress.status_code == 200, progress.text
        c_item = progress.json()["items"][0]
        assert c_item["status"] == "FROZEN"
        assert c_item["freeze_started_at"] is not None
        assert "内部核查" not in progress.text
        assert "freeze_reason" not in c_item
        assert [event["event_type"] for event in c_item["events"]] == [
            "submitted",
            "approved",
            "frozen",
        ]

        detail = await client.get(
            f"/api/v1/school/account-terminations/{term_id}", headers=approver2
        )
        assert detail.status_code == 200, detail.text
        assert detail.json()["freeze_reason"] == "内部核查：疑似误操作"
        assert detail.json()["events"][-1]["event_type"] == "frozen"
        assert detail.json()["events"][-1]["reason"] == "内部核查：疑似误操作"

        # 模拟已冻结一天后解冻并顺延 2 天：保留期 = 原截止 + 1 天暂停 + 2 天延长
        await _execute(
            "update account_termination_requests set freeze_started_at = now() - interval '1 day' "
            "where id = :id",
            id=UUID(term_id),
        )
        unfrozen = await client.post(
            f"/api/v1/school/account-terminations/{term_id}/unfreeze",
            headers={**approver1, **_idem("bs-del-ui-key-0013")},
            json={"reason": "核查完成，延长两天", "extend_days": 2},
        )
        assert unfrozen.status_code == 200, unfrozen.text
        assert unfrozen.json()["status"] == "RETENTION_READONLY"

        after = await client.get("/api/v1/campus/account-termination/me", headers=read_headers)
        assert after.status_code == 200, after.text
        after_item = after.json()["items"][0]
        assert after_item["status"] == "RETENTION_READONLY"
        assert after_item["freeze_started_at"] is None
        assert _dt(after_item["retention_end_at"]) >= original + timedelta(days=3)
        assert [event["event_type"] for event in after_item["events"]] == [
            "submitted",
            "approved",
            "frozen",
            "unfrozen",
        ]


@pytest.mark.asyncio
async def test_bs_m5_del_ui_rejected_reason_visible_to_self(env: TermEnv) -> None:
    async with _client() as client:
        student = await _login(client, STUDENT)
        approver = await _login(client, APPROVER1)
        submitted = await client.post(
            "/api/v1/campus/account-termination",
            headers={**student, **_idem("bs-del-ui-key-0020")},
            json={"reason": "个人原因"},
        )
        assert submitted.status_code == 201, submitted.text
        approval_id = submitted.json()["approval_request_id"]
        rejected = await client.post(
            f"/api/v1/school/approvals/{approval_id}/reject",
            headers={**approver, **_idem("bs-del-ui-key-0021")},
            json={"reason": "材料不足，请补充说明"},
        )
        assert rejected.status_code == 200, rejected.text

        progress = await client.get(
            "/api/v1/campus/account-termination/me", headers=student
        )
        assert progress.status_code == 200, progress.text
        item = progress.json()["items"][0]
        assert item["status"] == "REJECTED"
        assert item["reject_reason"] == "材料不足，请补充说明"
        assert [event["event_type"] for event in item["events"]] == ["submitted", "rejected"]
        assert set(item["events"][1]) == {"event_type", "created_at"}