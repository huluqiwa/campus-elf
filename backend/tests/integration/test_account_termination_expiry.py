"""M5-DEL-05 到期匿名化、删除证明与到期 worker 集成测试。

真实 PG（租户 RLS 连接）+ Redis + 本地对象存储目录：覆盖完整 A5 匿名化与留存、
未到期/暂停/异常跳过、跨租户隔离、对象/数据库失败回滚与重试、并发收敛。
"""

import asyncio
import json
import os
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.storage.objects import LocalObjectStore, ObjectStoreError
from app.termination import expiry
from app.termination.expiry import (
    anon_subject_no,
    compute_scope_hash,
    evidence_object_key,
    process_due_account_terminations,
)
from tests.integration.test_account_termination import (
    PASSWORD,
    SCHOOL_A,
    STUDENT,
    TermEnv,
    _client,
    _execute,
    _login_tokens,
    _retained_termination,
    _rows,
    term_env,
)
from tests.support.db import make_test_engine, upgrade_test_database
from tests.support.dsn import assert_test_database_dsn

pytestmark = [pytest.mark.integration]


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


def _store(tmp_path: Path) -> LocalObjectStore:
    return LocalObjectStore(tmp_path / "objects")


async def _insert_direct_request(
    *,
    tenant_id: UUID,
    subject_id: UUID,
    requested_by: UUID,
    approved_by: UUID,
    status: str = "RETENTION_READONLY",
    end_delta: timedelta = timedelta(days=-1),
) -> UUID:
    """直接写入一笔保留期/暂停状态的终止申请（不经过审批链路的隔离用例）。"""

    now = datetime.now(UTC)
    start = now - timedelta(days=5)
    end = now + end_delta
    appeal_at = now if status == "APPEALED" else None
    freeze_at = now if status == "FROZEN" else None
    freeze_reason = "复核冻结" if status == "FROZEN" else None
    engine = make_test_engine("admin")
    try:
        async with engine.begin() as conn:
            request_id = await conn.scalar(
                text(
                    """
                    insert into account_termination_requests (
                        tenant_id, subject_user_id, initiator_type, requested_by, status,
                        approved_by, retention_start_at, retention_end_at,
                        freeze_started_at, freeze_reason, appeal_submitted_at
                    ) values (
                        :tid, :uid, 'ADMIN', :req, :status,
                        :appr, :start, :end, :freeze_at, :freeze_reason, :appeal_at
                    ) returning id
                    """
                ),
                {
                    "tid": tenant_id,
                    "uid": subject_id,
                    "req": requested_by,
                    "appr": approved_by,
                    "status": status,
                    "start": start,
                    "end": end,
                    "freeze_at": freeze_at,
                    "freeze_reason": freeze_reason,
                    "appeal_at": appeal_at,
                },
            )
    finally:
        await engine.dispose()
    assert request_id is not None
    return UUID(str(request_id))


async def _fetch_one(sql: str, **params: Any) -> Any:
    """执行一条 SQL（写语句随事务提交）并返回首行 mapping。"""

    engine = make_test_engine("admin")
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return result.mappings().first()
    finally:
        await engine.dispose()


async def _set_user_status(tenant_id: UUID, user_id: UUID, status: str) -> None:
    await _execute(
        "update users set status = :status where tenant_id = :tid and id = :uid",
        status=status,
        tid=tenant_id,
        uid=user_id,
    )


async def _seed_subject_extras(env: TermEnv) -> dict[str, Any]:
    """为 env.student_id 写入覆盖 A5 各分支的档案、AI、请假、消息数据。"""

    tid = env.tenant_a
    uid = env.student_id
    now = datetime.now(UTC)

    await _execute(
        """
        update users
           set mfa_enabled = true,
               mfa_secret_enc = 'enc-mfa-secret',
               mfa_last_used_step = 42,
               last_login_at = now(),
               failed_login_attempts = 3,
               failed_login_window_started_at = now(),
               locked_until = now() + interval '1 hour'
         where tenant_id = :tid and id = :uid
        """,
        tid=tid,
        uid=uid,
    )
    await _execute(
        "insert into password_history (tenant_id, user_id, password_hash) "
        "values (:tid, :uid, 'old-hash-1')",
        tid=tid,
        uid=uid,
    )
    await _execute(
        "insert into password_reset_tokens (tenant_id, user_id, token_hash, expires_at) "
        "values (:tid, :uid, :hash, now() + interval '1 hour')",
        tid=tid,
        uid=uid,
        hash=f"reset-{uuid4().hex}",
    )
    await _execute(
        "insert into mfa_recovery_codes (tenant_id, user_id, code_hash) "
        "values (:tid, :uid, :hash)",
        tid=tid,
        uid=uid,
        hash=f"mfa-{uuid4().hex}",
    )
    class_head = await _fetch_one(
        """
        insert into classes (tenant_id, entry_year, grade, name, status,
                              head_teacher_id, counselor_id)
        values (:tid, 2025, '高一', '高一1班', 'active', :uid, :other)
        returning id
        """,
        tid=tid,
        uid=uid,
        other=env.approver1_id,
    )
    class_counselor = await _fetch_one(
        """
        insert into classes (tenant_id, entry_year, grade, name, status,
                              head_teacher_id, counselor_id)
        values (:tid, 2025, '高一', '高一2班', 'active', :other, :uid)
        returning id
        """,
        tid=tid,
        other=env.approver1_id,
        uid=uid,
    )
    await _execute(
        """
        insert into students (tenant_id, user_id, student_no, name, gender, class_id,
                               id_card_enc, id_card_hmac, id_card_mask)
        values (:tid, :uid, 'S2026001', '测试用户', 'male', :class_id,
                'id-enc', 'id-hmac-001', '110***********1234')
        """,
        tid=tid,
        uid=uid,
        class_id=class_head["id"],
    )
    conv = await _fetch_one(
        """
        insert into conversations (tenant_id, user_id, title, status, last_message_at)
        values (:tid, :uid, '旧会话标题', 'active', now())
        returning id
        """,
        tid=tid,
        uid=uid,
    )
    msg_id = await _fetch_one(
        """
        insert into conversation_messages (
            tenant_id, conversation_id, role, content, reasoning_summary,
            citations_json, token_usage, trace_id, status
        ) values (
            :tid, :conv, 'assistant', '旧回答正文', '旧推理摘要',
            cast(cast(:citations as text) as jsonb),
            cast(cast(:usage as text) as jsonb), 'trace-old-1', 'completed'
        )
        returning id
        """,
        tid=tid,
        conv=conv["id"],
        citations='[{"doc":"old"}]',
        usage='{"total":12}',
    )
    await _execute(
        """
        insert into chat_traces (tenant_id, user_id, conversation_id, turn_id, route_path)
        values (:tid, :uid, :conv, :turn, 'fast')
        """,
        tid=tid,
        uid=uid,
        conv=conv["id"],
        turn=uuid4(),
    )
    feedback = await _fetch_one(
        """
        insert into ai_feedback (
            tenant_id, user_id, conversation_id, turn_id, message_id, trace_id,
            rating, reason_tags, comment, content_snapshot_enc, status
        ) values (
            :tid, :uid, :conv, :turn, :msg, 'trace-old-1',
            'helpful', '["inaccurate"]'::jsonb, '旧反馈意见', 'enc-snapshot', 'submitted'
        )
        returning id
        """,
        tid=tid,
        uid=uid,
        conv=conv["id"],
        turn=uuid4(),
        msg=msg_id["id"],
    )
    await _execute(
        "insert into ai_feedback_replies (tenant_id, feedback_id, sender_id, content) "
        "values (:tid, :fid, :uid, '回复保留正文')",
        tid=tid,
        fid=feedback["id"],
        uid=uid,
    )
    leave = await _fetch_one(
        """
        insert into leave_requests (
            tenant_id, student_id, approver_id, student_name, student_no, class_name,
            reason, days, start_date, end_date, status, submitted_at, decided_at
        ) values (
            :tid, :uid, :appr, '测试用户', 'S2026001', '高一1班',
            '发烧请假', 2, '2026-12-10', '2026-12-11', 'APPROVED', now(), now()
        )
        returning id
        """,
        tid=tid,
        uid=uid,
        appr=env.approver1_id,
    )
    await _execute(
        """
        insert into leave_status_history (tenant_id, leave_id, from_status, to_status,
                                          actor_id, reason)
        values (:tid, :lid, 'PENDING', 'APPROVED', :uid, '同意')
        """,
        tid=tid,
        lid=leave["id"],
        uid=uid,
    )
    leave_type = await _fetch_one(
        """
        insert into approval_types (tenant_id, code, name)
        values (:tid, 'LEAVE', '请假审批')
        on conflict (tenant_id, code) do update set name = excluded.name
        returning id
        """,
        tid=tid,
    )
    payload = {
        "student_user_id": str(uid),
        "student_name": "测试用户",
        "student_no": "S2026001",
        "class_name": "高一1班",
        "reason": "发烧请假",
        "days": 2,
    }
    leave_approval = await _fetch_one(
        """
        insert into approval_requests (
            tenant_id, type_id, leave_request_id, submitter_id, status, current_step,
            title, payload_json, result, completed_at
        ) values (
            :tid, :type_id, :lid, :uid, 'APPROVED', 1,
            '测试用户 请假申请（2天）', cast(cast(:payload as text) as jsonb), 'approve', now()
        )
        returning id
        """,
        tid=tid,
        type_id=leave_type["id"],
        lid=leave["id"],
        uid=uid,
        payload=json.dumps(payload, ensure_ascii=False),
    )
    thread = await _fetch_one(
        """
        insert into message_threads (tenant_id, channel, source_tenant_id, subject, created_by)
        values (:tid, 'TENANT', :tid, '保留线程', :admin)
        returning id
        """,
        tid=tid,
        admin=env.admin_id,
    )
    await _execute(
        """
        insert into messages (tenant_id, thread_id, sender_id, receiver_id, content)
        values (:tid, :thread, :admin, :uid, '保留站内信正文')
        """,
        tid=tid,
        thread=thread["id"],
        admin=env.admin_id,
        uid=uid,
    )
    return {
        "class_head": UUID(str(class_head["id"])),
        "class_counselor": UUID(str(class_counselor["id"])),
        "conversation": UUID(str(conv["id"])),
        "leave": UUID(str(leave["id"])),
        "leave_approval": UUID(str(leave_approval["id"])),
        "now": now,
    }


@pytest.mark.asyncio
async def test_expiry_full_anonymization_proof_and_retention(
    env: TermEnv, tmp_path: Path
) -> None:
    """到期申请：完整 A5 匿名化、证明/哈希/对象、审计/事件、旧会话失效与幂等复跑。"""

    store = _store(tmp_path)
    async with _client() as client:
        term_id, term_approval_id = await _retained_termination(
            client, env.student_id, "exp01"
        )
        readonly_tokens = await _login_tokens(client, STUDENT)
        readonly_headers = {"Authorization": f"Bearer {readonly_tokens['access_token']}"}
        old_refresh = readonly_tokens["refresh_token"]

        extras = await _seed_subject_extras(env)
        token_version_before = (
            await _fetch_one(
                "select token_version from users where id = :uid", uid=env.student_id
            )
        )["token_version"]
        expired_family = uuid4()
        await _execute(
            """
            insert into refresh_tokens (
                tenant_id, user_id, jti, family_id, token_hash, expires_at, last_seen_at
            ) values (
                :tid, :uid, :jti, :fam, :hash, now() - interval '1 hour', now()
            )
            """,
            tid=env.tenant_a,
            uid=env.student_id,
            jti=uuid4(),
            fam=expired_family,
            hash=f"expired-{uuid4().hex}",
        )

        # 确认匿名化前确有将被清理/脱敏的数据
        for table in (
            "password_history",
            "password_reset_tokens",
            "mfa_recovery_codes",
            "user_roles",
            "data_scopes",
        ):
            pre = await _fetch_one(
                f"select count(*) as n from {table} where tenant_id = :tid and user_id = :uid",
                tid=env.tenant_a,
                uid=env.student_id,
            )
            assert pre["n"] > 0, f"{table} 测试前置数据缺失"

        await _execute(
            "update account_termination_requests "
            "set retention_start_at = now() - interval '6 days', "
            "retention_end_at = now() - interval '1 day' where id = :id",
            id=UUID(term_id),
        )
        result = await process_due_account_terminations(
            store=store, tenant_ids=[env.tenant_a]
        )
        assert result == {
            "tenants": 1,
            "candidates": 1,
            "processed": 1,
            "skipped": 0,
            "failed": 0,
        }

        # 账号/会话失效
        me = await client.get("/api/v1/auth/me", headers=readonly_headers)
        assert me.status_code == 401
        refresh = await client.post(
            "/api/v1/auth/refresh", json={"refresh_token": old_refresh}
        )
        assert refresh.status_code == 401
        old_login = await client.post(
            "/api/v1/auth/login",
            json={
                "realm": "tenant",
                "school_code": SCHOOL_A,
                "login_id": STUDENT,
                "password": PASSWORD,
            },
        )
        assert old_login.status_code == 401

    user = await _fetch_one(
        "select * from users where tenant_id = :tid and id = :uid",
        tid=env.tenant_a,
        uid=env.student_id,
    )
    assert user["status"] == "deleted"
    assert user["login_id"] == f"anon-{env.student_id}"
    assert user["display_name"] is None and user["email"] is None
    assert user["password_hash"] == f"!deleted-{env.student_id}"
    assert user["must_change_password"] is False
    assert user["mfa_secret_enc"] is None and user["mfa_enabled"] is False
    assert user["mfa_last_used_step"] is None
    assert user["last_login_at"] is None and user["password_changed_at"] is None
    assert user["failed_login_attempts"] == 0
    assert user["failed_login_window_started_at"] is None and user["locked_until"] is None
    assert user["token_version"] == token_version_before + 1

    active_tokens = await _rows(
        "select revoked_at, revoked_reason from refresh_tokens "
        "where tenant_id = :tid and user_id = :uid and expires_at > now()",
        tid=env.tenant_a,
        uid=env.student_id,
    )
    assert len(active_tokens) == 1
    assert active_tokens[0]["revoked_reason"] == "account_deleted"
    assert active_tokens[0]["revoked_at"] is not None
    expired_token = await _fetch_one(
        "select revoked_at from refresh_tokens where family_id = :fam",
        fam=expired_family,
    )
    assert expired_token["revoked_at"] is None

    for table in (
        "password_history",
        "password_reset_tokens",
        "mfa_recovery_codes",
        "user_roles",
        "data_scopes",
        "students",
    ):
        left = await _fetch_one(
            f"select count(*) as n from {table} where tenant_id = :tid and user_id = :uid",
            tid=env.tenant_a,
            uid=env.student_id,
        )
        assert left["n"] == 0, f"{table} 未清空"

    head = await _fetch_one(
        "select head_teacher_id, counselor_id from classes where id = :id",
        id=extras["class_head"],
    )
    assert head["head_teacher_id"] is None and head["counselor_id"] == env.approver1_id
    counselor = await _fetch_one(
        "select head_teacher_id, counselor_id from classes where id = :id",
        id=extras["class_counselor"],
    )
    assert counselor["head_teacher_id"] == env.approver1_id
    assert counselor["counselor_id"] is None

    conv = await _fetch_one(
        "select title, status from conversations where id = :id", id=extras["conversation"]
    )
    assert conv["title"] is None and conv["status"] == "deleted"
    msg = await _fetch_one(
        "select content, reasoning_summary, citations_json, status, token_usage "
        "from conversation_messages where conversation_id = :id",
        id=extras["conversation"],
    )
    assert msg["content"] == "" and msg["reasoning_summary"] is None
    assert msg["citations_json"] is None and msg["status"] == "deleted"
    assert msg["token_usage"] == {"total": 12}
    trace = await _fetch_one(
        "select user_id from chat_traces where tenant_id = :tid and user_id = :uid",
        tid=env.tenant_a,
        uid=env.student_id,
    )
    assert trace is not None
    feedback = await _fetch_one(
        "select user_id, comment, content_snapshot_enc, status "
        "from ai_feedback where tenant_id = :tid and conversation_id = :conv",
        tid=env.tenant_a,
        conv=extras["conversation"],
    )
    assert feedback["user_id"] is None and feedback["comment"] is None
    assert feedback["content_snapshot_enc"] is None and feedback["status"] == "anonymized"
    reply = await _fetch_one(
        "select sender_id, content from ai_feedback_replies where tenant_id = :tid",
        tid=env.tenant_a,
    )
    assert reply["sender_id"] == env.student_id and reply["content"] == "回复保留正文"

    anon_no = anon_subject_no(env.student_id)
    leave = await _fetch_one(
        "select student_name, student_no, reason, class_name, days, status "
        "from leave_requests where id = :id",
        id=extras["leave"],
    )
    assert leave["student_name"] == "已注销用户"
    assert leave["student_no"] == anon_no
    assert leave["reason"] == "[已匿名化]"
    assert leave["class_name"] == "高一1班" and leave["days"] == 2
    assert leave["status"] == "APPROVED"
    leave_approval = await _fetch_one(
        "select title, payload_json from approval_requests where id = :id",
        id=extras["leave_approval"],
    )
    assert leave_approval["title"] == "已注销用户 请假申请（2天）"
    leave_payload = leave_approval["payload_json"]
    if isinstance(leave_payload, str):
        leave_payload = json.loads(leave_payload)
    assert leave_payload["student_name"] == "已注销用户"
    assert leave_payload["student_no"] == anon_no
    assert leave_payload["reason"] == "[已匿名化]"
    assert leave_payload["class_name"] == "高一1班"

    term_approval = await _fetch_one(
        "select payload_json from approval_requests where id = :id",
        id=UUID(term_approval_id),
    )
    term_payload = term_approval["payload_json"]
    if isinstance(term_payload, str):
        term_payload = json.loads(term_payload)
    assert term_payload["subject_login_id"] == anon_no
    assert term_payload["subject_display_name"] == "已注销用户"
    assert "reason" not in term_payload

    history = await _fetch_one(
        "select actor_id, reason from leave_status_history where leave_id = :lid",
        lid=extras["leave"],
    )
    assert history["actor_id"] == env.student_id and history["reason"] == "同意"
    kept_message = await _fetch_one(
        "select receiver_id, content from messages "
        "where tenant_id = :tid and receiver_id = :uid and content = '保留站内信正文'",
        tid=env.tenant_a,
        uid=env.student_id,
    )
    assert kept_message["content"] == "保留站内信正文"

    request = await _fetch_one(
        "select * from account_termination_requests where id = :id", id=UUID(term_id)
    )
    assert request["status"] == "ANONYMIZED"
    assert request["proof_id"] is not None
    scope = request["deletion_scope_json"]
    if isinstance(scope, str):
        scope = json.loads(scope)
    counts = scope["counts"]
    assert counts == {
        "users_anonymized": 1,
        "refresh_tokens_revoked": 1,
        "password_history_deleted": 1,
        "password_reset_tokens_deleted": 1,
        "mfa_recovery_codes_deleted": 1,
        "user_roles_deleted": 1,
        "data_scopes_deleted": 1,
        "class_references_cleared": 2,
        "teacher_profiles_deleted": 0,
        "student_profiles_deleted": 1,
        "conversations_anonymized": 1,
        "conversation_messages_anonymized": 1,
        "ai_feedback_anonymized": 1,
        "leave_requests_redacted": 1,
        "leave_approvals_redacted": 1,
        "termination_approvals_redacted": 1,
    }

    proof = await _fetch_one(
        "select * from deletion_proofs where tenant_id = :tid and request_id = :rid",
        tid=env.tenant_a,
        rid=UUID(term_id),
    )
    assert proof["id"] == request["proof_id"]
    assert proof["scope_hash"] == compute_scope_hash(scope)
    assert len(proof["scope_hash"]) == 64
    assert proof["backup_expiry_at"] - proof["generated_at"] == timedelta(days=180)
    expected_key = evidence_object_key(env.tenant_a, UUID(term_id))
    assert proof["evidence_object_key"] == expected_key
    raw = await store.get(expected_key)
    evidence = json.loads(raw)
    assert evidence["scope_hash"] == proof["scope_hash"]
    assert evidence["request_id"] == term_id
    assert evidence["tenant_id"] == str(env.tenant_a)
    assert evidence["counts"] == counts
    assert evidence["policy"] == "A5" and evidence["schema_version"] == 1
    for forbidden in (
        STUDENT,
        "term-student@example.test",
        "测试用户",
        "撤权测试",
        "发烧请假",
        "旧回答正文",
        "旧推理摘要",
        "旧反馈意见",
        "S2026001",
    ):
        assert forbidden not in raw.decode("utf-8")

    events = await _rows(
        "select event_type, actor_id, reason, idempotency_key "
        "from account_termination_events where request_id = :id order by created_at",
        id=UUID(term_id),
    )
    anonymized_events = [e for e in events if e["event_type"] == "anonymized"]
    assert len(anonymized_events) == 1
    assert anonymized_events[0]["actor_id"] is None
    assert anonymized_events[0]["reason"] is None
    assert anonymized_events[0]["idempotency_key"] is None

    audits = await _rows(
        "select actor_realm, actor_id, resource_type, resource_id, result, metadata_json "
        "from audit_logs where action = 'school.account_termination.anonymized'"
    )
    assert len(audits) == 1
    audit = audits[0]
    assert audit["actor_realm"] == "system" and audit["actor_id"] is None
    assert audit["resource_type"] == "account_termination_request"
    assert audit["resource_id"] == term_id and audit["result"] == "success"
    meta = audit["metadata_json"]
    if isinstance(meta, str):
        meta = json.loads(meta)
    assert meta["subject_user_id"] == str(env.student_id)
    assert meta["proof_id"] == str(proof["id"])
    assert meta["scope_hash"] == proof["scope_hash"]
    assert meta["counts"] == counts
    assert meta["replaced_user_status"] == "retention_readonly"
    assert meta["final_user_status"] == "deleted"
    assert meta["notified"] is False
    assert meta["backup_expiry_at"].startswith(proof["backup_expiry_at"].isoformat()[:19])
    meta_text = json.dumps(meta, ensure_ascii=False)
    for forbidden in (STUDENT, "term-student@example.test", "测试用户", "撤权测试"):
        assert forbidden not in meta_text

    # 重复运行：无候选、无新增副作用
    rerun = await process_due_account_terminations(store=store, tenant_ids=[env.tenant_a])
    assert rerun == {
        "tenants": 1,
        "candidates": 0,
        "processed": 0,
        "skipped": 0,
        "failed": 0,
    }
    assert (
        await _fetch_one(
            "select count(*) as n from deletion_proofs where request_id = :rid",
            rid=UUID(term_id),
        )
    )["n"] == 1
    assert (
        await _fetch_one(
            "select count(*) as n from audit_logs "
            "where action = 'school.account_termination.anonymized'"
        )
    )["n"] == 1
    assert (
        await _fetch_one(
            "select count(*) as n from account_termination_events "
            "where request_id = :rid and event_type = 'anonymized'",
            rid=UUID(term_id),
        )
    )["n"] == 1


@pytest.mark.asyncio
async def test_expiry_skips_non_due_paused_and_other_tenant(
    env: TermEnv, tmp_path: Path
) -> None:
    """未到期、APPEALED、FROZEN、终态不处理；指定租户处理不触碰租户 B。"""

    store = _store(tmp_path)
    b_admin = await _fetch_one(
        "select id from users where tenant_id = :tid and login_id = 'term-b-admin'",
        tid=env.tenant_b,
    )
    # 租户 A：未到期 / APPEALED / FROZEN / REJECTED 各一（均回填过期或接近的 retention_end_at）
    future_req = await _insert_direct_request(
        tenant_id=env.tenant_a,
        subject_id=env.student_noperm_id,
        requested_by=env.admin_id,
        approved_by=env.approver1_id,
        end_delta=timedelta(days=2),
    )
    await _set_user_status(env.tenant_a, env.student_noperm_id, "retention_readonly")
    appealed_req = await _insert_direct_request(
        tenant_id=env.tenant_a,
        subject_id=env.student_noemail_id,
        requested_by=env.admin_id,
        approved_by=env.approver1_id,
        status="APPEALED",
    )
    await _set_user_status(env.tenant_a, env.student_noemail_id, "retention_readonly")
    frozen_req = await _insert_direct_request(
        tenant_id=env.tenant_a,
        subject_id=env.todo_only_id,
        requested_by=env.admin_id,
        approved_by=env.approver1_id,
        status="FROZEN",
    )
    await _set_user_status(env.tenant_a, env.todo_only_id, "retention_readonly")
    rejected_req = await _insert_direct_request(
        tenant_id=env.tenant_a,
        subject_id=env.dual_id,
        requested_by=env.admin_id,
        approved_by=env.approver1_id,
        status="REJECTED",
    )
    await _set_user_status(env.tenant_a, env.dual_id, "retention_readonly")

    # 租户 B：一笔真正到期且用户只读的申请，不应被租户 A 的批处理触碰
    b_req = await _insert_direct_request(
        tenant_id=env.tenant_b,
        subject_id=env.b_student_id,
        requested_by=UUID(str(b_admin["id"])),
        approved_by=UUID(str(b_admin["id"])),
    )
    await _set_user_status(env.tenant_b, env.b_student_id, "retention_readonly")

    result = await process_due_account_terminations(
        store=store, tenant_ids=[env.tenant_a]
    )
    assert result == {
        "tenants": 1,
        "candidates": 0,
        "processed": 0,
        "skipped": 0,
        "failed": 0,
    }
    for req_id in (future_req, appealed_req, frozen_req, rejected_req, b_req):
        row = await _fetch_one(
            "select status, proof_id from account_termination_requests where id = :id",
            id=req_id,
        )
        assert row["proof_id"] is None
        assert row["status"] != "ANONYMIZED"
    assert (
        await _fetch_one(
            "select count(*) as n from deletion_proofs where tenant_id = any(:tids)",
            tids=[env.tenant_a, env.tenant_b],
        )
    )["n"] == 0

    b_user = await _fetch_one(
        "select status, login_id from users where tenant_id = :tid and id = :uid",
        tid=env.tenant_b,
        uid=env.b_student_id,
    )
    assert b_user["status"] == "retention_readonly"
    assert b_user["login_id"] == "term-b-student"

    # 处理租户 B 时才真正触发，且只动 B
    b_result = await process_due_account_terminations(
        store=store, tenant_ids=[env.tenant_b]
    )
    assert b_result == {
        "tenants": 1,
        "candidates": 1,
        "processed": 1,
        "skipped": 0,
        "failed": 0,
    }
    b_request = await _fetch_one(
        "select status, proof_id from account_termination_requests where id = :id",
        id=b_req,
    )
    assert b_request["status"] == "ANONYMIZED" and b_request["proof_id"] is not None


@pytest.mark.asyncio
async def test_expiry_skips_status_mismatch_without_side_effects(
    env: TermEnv, tmp_path: Path
) -> None:
    """申请到期但用户状态异常：不改数据、不写证明/事件/审计，计 skipped。"""

    store = _store(tmp_path)
    await _execute(
        "insert into students (tenant_id, user_id, student_no, name) "
        "values (:tid, :uid, 'S-MISMATCH', '测试用户')",
        tid=env.tenant_a,
        uid=env.student_id,
    )
    req_id = await _insert_direct_request(
        tenant_id=env.tenant_a,
        subject_id=env.student_id,
        requested_by=env.admin_id,
        approved_by=env.approver1_id,
    )
    # 用户仍为 active（与 RETENTION_READONLY 不一致）
    result = await process_due_account_terminations(
        store=store, tenant_ids=[env.tenant_a]
    )
    assert result == {
        "tenants": 1,
        "candidates": 1,
        "processed": 0,
        "skipped": 1,
        "failed": 0,
    }
    row = await _fetch_one(
        "select status, proof_id from account_termination_requests where id = :id",
        id=req_id,
    )
    assert row["status"] == "RETENTION_READONLY" and row["proof_id"] is None
    user = await _fetch_one(
        "select status, login_id from users where id = :uid", uid=env.student_id
    )
    assert user["status"] == "active" and user["login_id"] == STUDENT
    assert (
        await _fetch_one(
            "select count(*) as n from students where tenant_id = :tid and user_id = :uid",
            tid=env.tenant_a,
            uid=env.student_id,
        )
    )["n"] == 1
    assert (
        await _fetch_one("select count(*) as n from deletion_proofs")
    )["n"] == 0
    assert (
        await _fetch_one(
            "select count(*) as n from audit_logs "
            "where action = 'school.account_termination.anonymized'"
        )
    )["n"] == 0


class _RecordingStore:
    """包装本地对象存储：记录 put/delete 并可注入 put 失败。"""

    def __init__(self, inner: LocalObjectStore, *, fail_put: bool = False) -> None:
        self.inner = inner
        self.fail_put = fail_put
        self.put_keys: list[str] = []
        self.deleted_keys: list[str] = []

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        if self.fail_put:
            raise ObjectStoreError("injected put failure")
        self.put_keys.append(key)
        await self.inner.put(key, data, content_type)

    async def get(self, key: str) -> bytes:
        return await self.inner.get(key)

    async def copy(self, source_key: str, dest_key: str) -> None:
        await self.inner.copy(source_key, dest_key)

    async def delete(self, key: str) -> None:
        self.deleted_keys.append(key)
        await self.inner.delete(key)


@pytest.mark.asyncio
async def test_expiry_put_failure_rolls_back_then_retry_succeeds(
    env: TermEnv, tmp_path: Path
) -> None:
    """对象存储 put 失败：事务回滚、证据 best-effort 清理，修复后重试成功。"""

    await _set_user_status(env.tenant_a, env.student_id, "retention_readonly")
    await _execute(
        "insert into students (tenant_id, user_id, student_no, name) "
        "values (:tid, :uid, 'S-PUTFAIL', '测试用户')",
        tid=env.tenant_a,
        uid=env.student_id,
    )
    req_id = await _insert_direct_request(
        tenant_id=env.tenant_a,
        subject_id=env.student_id,
        requested_by=env.admin_id,
        approved_by=env.approver1_id,
    )
    failing = _RecordingStore(_store(tmp_path), fail_put=True)
    result = await process_due_account_terminations(
        store=failing, tenant_ids=[env.tenant_a]
    )
    assert result["failed"] == 1 and result["processed"] == 0
    assert failing.deleted_keys == [evidence_object_key(env.tenant_a, req_id)]

    row = await _fetch_one(
        "select status, proof_id from account_termination_requests where id = :id",
        id=req_id,
    )
    assert row["status"] == "RETENTION_READONLY" and row["proof_id"] is None
    user = await _fetch_one(
        "select status, login_id from users where id = :uid", uid=env.student_id
    )
    assert user["status"] == "retention_readonly" and user["login_id"] == STUDENT
    assert (
        await _fetch_one(
            "select count(*) as n from students where tenant_id = :tid and user_id = :uid",
            tid=env.tenant_a,
            uid=env.student_id,
        )
    )["n"] == 1
    assert (await _fetch_one("select count(*) as n from deletion_proofs"))["n"] == 0
    assert (
        await _fetch_one(
            "select count(*) as n from audit_logs "
            "where action = 'school.account_termination.anonymized'"
        )
    )["n"] == 0

    retry = await process_due_account_terminations(
        store=_RecordingStore(_store(tmp_path)), tenant_ids=[env.tenant_a]
    )
    assert retry == {
        "tenants": 1,
        "candidates": 1,
        "processed": 1,
        "skipped": 0,
        "failed": 0,
    }


@pytest.mark.asyncio
async def test_expiry_db_failure_after_upload_cleans_object_and_rolls_back(
    env: TermEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """对象已上传后数据库步骤异常：库全回滚、删除证据对象、申请可重试。"""

    await _set_user_status(env.tenant_a, env.student_id, "retention_readonly")
    req_id = await _insert_direct_request(
        tenant_id=env.tenant_a,
        subject_id=env.student_id,
        requested_by=env.admin_id,
        approved_by=env.approver1_id,
    )
    store = _RecordingStore(_store(tmp_path))

    async def _boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("injected audit failure")

    monkeypatch.setattr(expiry, "append_audit", _boom)
    result = await process_due_account_terminations(store=store, tenant_ids=[env.tenant_a])
    assert result["failed"] == 1 and result["processed"] == 0
    expected_key = evidence_object_key(env.tenant_a, req_id)
    assert store.put_keys == [expected_key]
    assert store.deleted_keys == [expected_key]
    with pytest.raises(ObjectStoreError):
        await store.get(expected_key)
    row = await _fetch_one(
        "select status, proof_id from account_termination_requests where id = :id",
        id=req_id,
    )
    assert row["status"] == "RETENTION_READONLY" and row["proof_id"] is None
    user = await _fetch_one(
        "select status, login_id from users where id = :uid", uid=env.student_id
    )
    assert user["status"] == "retention_readonly" and user["login_id"] == STUDENT
    assert (await _fetch_one("select count(*) as n from deletion_proofs"))["n"] == 0
    assert (
        await _fetch_one(
            "select count(*) as n from account_termination_events "
            "where request_id = :rid and event_type = 'anonymized'",
            rid=req_id,
        )
    )["n"] == 0
    assert (
        await _fetch_one(
            "select count(*) as n from audit_logs "
            "where action = 'school.account_termination.anonymized'"
        )
    )["n"] == 0

    monkeypatch.undo()
    retry = await process_due_account_terminations(
        store=_RecordingStore(_store(tmp_path)), tenant_ids=[env.tenant_a]
    )
    assert retry["processed"] == 1 and retry["failed"] == 0


@pytest.mark.asyncio
async def test_expiry_concurrent_workers_single_winner(
    env: TermEnv, tmp_path: Path
) -> None:
    """两个到期 worker 并发：行锁 + 状态复核收敛为单次匿名化/单证明。"""

    await _set_user_status(env.tenant_a, env.student_id, "retention_readonly")
    req_id = await _insert_direct_request(
        tenant_id=env.tenant_a,
        subject_id=env.student_id,
        requested_by=env.admin_id,
        approved_by=env.approver1_id,
    )
    store = _RecordingStore(_store(tmp_path))
    first, second = await asyncio.gather(
        process_due_account_terminations(store=store, tenant_ids=[env.tenant_a]),
        process_due_account_terminations(store=store, tenant_ids=[env.tenant_a]),
    )
    assert first["failed"] == 0 and second["failed"] == 0
    assert first["processed"] + second["processed"] == 1
    assert first["processed"] == 1 or second["processed"] == 1
    assert (await _fetch_one("select count(*) as n from deletion_proofs"))["n"] == 1
    assert (
        await _fetch_one(
            "select count(*) as n from account_termination_events "
            "where request_id = :rid and event_type = 'anonymized'",
            rid=req_id,
        )
    )["n"] == 1
    assert (
        await _fetch_one(
            "select count(*) as n from audit_logs "
            "where action = 'school.account_termination.anonymized'"
        )
    )["n"] == 1
    assert len(set(store.put_keys)) == 1


@pytest.mark.asyncio
async def test_expiry_deletes_teacher_profile_and_teaching_relations(
    env: TermEnv, tmp_path: Path
) -> None:
    """教师档案删除并级联任教关系；班级引用按列清空。"""

    await _set_user_status(env.tenant_a, env.approver2_id, "retention_readonly")
    req_id = await _insert_direct_request(
        tenant_id=env.tenant_a,
        subject_id=env.approver2_id,
        requested_by=env.admin_id,
        approved_by=env.approver1_id,
    )
    teacher = await _fetch_one(
        """
        insert into teachers (tenant_id, user_id, employee_no, name)
        values (:tid, :uid, 'T2026001', '测试教师')
        returning id
        """,
        tid=env.tenant_a,
        uid=env.approver2_id,
    )
    course = await _fetch_one(
        "insert into courses (tenant_id, code, name) values (:tid, 'C-TEST-1', '数学') returning id",
        tid=env.tenant_a,
    )
    klass = await _fetch_one(
        """
        insert into classes (tenant_id, entry_year, grade, name, status, head_teacher_id)
        values (:tid, 2025, '高一', '高一3班', 'active', :uid)
        returning id
        """,
        tid=env.tenant_a,
        uid=env.approver2_id,
    )
    await _execute(
        """
        insert into teacher_class_courses (tenant_id, teacher_id, class_id, course_id, term)
        values (:tid, :teacher, :class_id, :course, '2026-F')
        """,
        tid=env.tenant_a,
        teacher=teacher["id"],
        class_id=klass["id"],
        course=course["id"],
    )

    result = await process_due_account_terminations(
        store=_store(tmp_path), tenant_ids=[env.tenant_a]
    )
    assert result["processed"] == 1
    assert (
        await _fetch_one(
            "select count(*) as n from teachers where tenant_id = :tid and user_id = :uid",
            tid=env.tenant_a,
            uid=env.approver2_id,
        )
    )["n"] == 0
    assert (
        await _fetch_one(
            "select count(*) as n from teacher_class_courses where tenant_id = :tid",
            tid=env.tenant_a,
        )
    )["n"] == 0
    klass_row = await _fetch_one(
        "select head_teacher_id from classes where id = :id", id=klass["id"]
    )
    assert klass_row["head_teacher_id"] is None
    scope = (
        await _fetch_one(
            "select deletion_scope_json from account_termination_requests where id = :id",
            id=req_id,
        )
    )["deletion_scope_json"]
    if isinstance(scope, str):
        scope = json.loads(scope)
    assert scope["counts"]["teacher_profiles_deleted"] == 1
    assert scope["counts"]["class_references_cleared"] == 1


@pytest.mark.asyncio
async def test_deletion_proof_rejects_non_hex_scope_hash(env: TermEnv) -> None:
    """删除证明 scope_hash 必须是 64 位小写十六进制；非 hex 写入被 CHECK 拒绝。"""

    req_id = await _insert_direct_request(
        tenant_id=env.tenant_a,
        subject_id=env.student_id,
        requested_by=env.admin_id,
        approved_by=env.approver1_id,
    )
    generated_at = datetime.now(UTC)
    engine = make_test_engine("admin")
    try:
        with pytest.raises(IntegrityError):
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        """
                        insert into deletion_proofs (
                            id, tenant_id, request_id, scope_hash,
                            backup_expiry_at, generated_at, evidence_object_key
                        ) values (
                            :proof_id, :tid, :rid, :scope_hash,
                            :backup_expiry_at, :generated_at, :object_key
                        )
                        """
                    ),
                    {
                        "proof_id": uuid4(),
                        "tid": env.tenant_a,
                        "rid": req_id,
                        "scope_hash": "G" * 64,
                        "generated_at": generated_at,
                        "backup_expiry_at": generated_at + timedelta(days=180),
                        "object_key": evidence_object_key(env.tenant_a, req_id),
                    },
                )
    finally:
        await engine.dispose()
    row = await _fetch_one(
        "select count(*) as n from deletion_proofs where tenant_id = :tid and request_id = :rid",
        tid=env.tenant_a,
        rid=req_id,
    )
    assert row["n"] == 0


@pytest.mark.asyncio
async def test_due_request_keyset_same_timestamp_pagination(
    env: TermEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一 retention_end_at 下 keyset 以 id 破平，翻页不重不漏。"""

    first_id = await _insert_direct_request(
        tenant_id=env.tenant_a,
        subject_id=env.student_id,
        requested_by=env.admin_id,
        approved_by=env.approver1_id,
    )
    second_id = await _insert_direct_request(
        tenant_id=env.tenant_a,
        subject_id=env.student_noperm_id,
        requested_by=env.admin_id,
        approved_by=env.approver1_id,
    )
    fixed_end = datetime.now(UTC) - timedelta(hours=1)
    for request_id in (first_id, second_id):
        await _execute(
            "update account_termination_requests set retention_end_at = :end "
            "where tenant_id = :tid and id = :rid",
            end=fixed_end,
            tid=env.tenant_a,
            rid=request_id,
        )
    monkeypatch.setattr(expiry, "EXPIRY_BATCH_SIZE", 1)

    page1 = await expiry._list_due_request_ids(env.tenant_a)
    assert page1 == [(min(first_id, second_id), fixed_end)]
    page2 = await expiry._list_due_request_ids(
        env.tenant_a, after=(page1[0][1], page1[0][0])
    )
    assert page2 == [(max(first_id, second_id), fixed_end)]
    page3 = await expiry._list_due_request_ids(
        env.tenant_a, after=(page2[0][1], page2[0][0])
    )
    assert page3 == []