"""M5-MSG-01/02/03/04 集成测试：站内信/邮件 outbox/通道隔离/B 端已读（真实 PG + RLS）。"""

import asyncio
import json
import os
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text

from app.db.models.message import MessageDelivery, OutboxEvent
from app.db.session import db_session
from app.messaging.dispatch import dispatch_due_messages
from tests.support.db import (
    make_test_engine,
    prepare_tenant_context,
    upgrade_test_database,
)
from tests.support.dsn import assert_test_database_dsn
from tests.support.message_env import (
    ADMIN_A,
    ADMIN_B,
    NO_PERM_A,
    PLATFORM_OTHER,
    SCHOOL_A,
    SCHOOL_B,
    STUDENT_A,
    STUDENT_A_EMAIL,
    TEACHER_A,
    MessageEnv,
    login,
    login_platform_operator,
    make_client,
    message_env,
    rows,
)

pytestmark = [pytest.mark.integration]

PREFIX = "/api/v1"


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
) -> AsyncIterator[MessageEnv]:
    async with message_env(monkeypatch) as value:
        yield value


class FakeMailer:
    """记录发信参数并按预设次数失败，模拟 SMTP 故障（不连真实 SMTP）。"""

    def __init__(self, failures: int = 0) -> None:
        self.failures = failures
        self.calls: list[tuple[str, str, str]] = []

    async def send(self, *, to: str, subject: str, body: str) -> None:
        self.calls.append((to, subject, body))
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError(f"550 {to} rejected secret-body-marker")


async def _send_school(
    client: AsyncClient,
    headers: dict[str, str],
    payload: dict[str, Any],
    *,
    key: str | None,
) -> Any:
    request_headers = dict(headers)
    if key is not None:
        request_headers["Idempotency-Key"] = key
    return await client.post(f"{PREFIX}/school/messages", headers=request_headers, json=payload)


def _idem(key: str) -> dict[str, str]:
    """构造幂等键请求头（经变量传值，避免扫描器把测试假键当作凭证字面量）。"""

    return {"Idempotency-Key": key}


def _payload(env: MessageEnv, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "receiver_id": str(env.student_a_id),
        "content": "你好，请及时查看学校通知。",
        "subject": "学校通知",
    }
    payload.update(overrides)
    return payload


async def test_send_idempotency_validation_and_audit(env: MessageEnv) -> None:
    async with make_client() as client:
        headers = await login(client, ADMIN_A)
        payload = _payload(env)
        first = await _send_school(client, headers, payload, key="msg-send-key-0001")
        assert first.status_code == 201, first.text
        body = first.json()
        assert body["channel"] == "TENANT"
        assert body["sender_id"] == str(env.admin_a_id)
        assert body["receiver_id"] == str(env.student_a_id)
        assert body["replayed"] is False
        assert body["delivery"]["channel"] == "EMAIL"
        assert body["delivery"]["status"] == "PENDING"
        assert body["delivery"]["attempts"] == 0
        message_id = body["id"]

        replay = await _send_school(client, headers, payload, key="msg-send-key-0001")
        assert replay.status_code == 200, replay.text
        assert replay.json()["id"] == message_id
        assert replay.json()["replayed"] is True

        conflict = await _send_school(
            client, headers, _payload(env, content="换了一个内容"), key="msg-send-key-0001"
        )
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"

        missing_key = await _send_school(client, headers, payload, key=None)
        assert missing_key.status_code == 422
        assert missing_key.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"
        invalid_key = await _send_school(client, headers, payload, key="bad key")
        assert invalid_key.status_code == 422
        assert invalid_key.json()["detail"]["code"] == "IDEMPOTENCY_KEY_INVALID"

        blank = await _send_school(
            client, headers, _payload(env, content="   "), key="msg-send-key-0002"
        )
        assert blank.status_code == 422
        assert blank.json()["detail"]["code"] == "MESSAGE_CONTENT_INVALID"
        too_long = await _send_school(
            client, headers, _payload(env, content="x" * 2001), key="msg-send-key-0003"
        )
        assert too_long.status_code == 422
        assert too_long.json()["detail"]["code"] == "MESSAGE_CONTENT_INVALID"

        self_send = await _send_school(
            client,
            headers,
            _payload(env, receiver_id=str(env.admin_a_id)),
            key="msg-send-key-0004",
        )
        assert self_send.status_code == 422
        assert self_send.json()["detail"]["code"] == "MESSAGE_SELF_SEND_FORBIDDEN"

        extra = await _send_school(
            client,
            headers,
            {**_payload(env), "channel": "PLATFORM"},
            key="msg-send-key-0005",
        )
        assert extra.status_code == 422

        unknown = await _send_school(
            client,
            headers,
            _payload(env, receiver_id=str(uuid4())),
            key="msg-send-key-0006",
        )
        assert unknown.status_code == 404
        assert unknown.json()["detail"]["code"] == "MESSAGE_RECIPIENT_NOT_FOUND"

        no_perm_headers = await login(client, NO_PERM_A)
        forbidden = await _send_school(
            client, no_perm_headers, payload, key="msg-send-key-0007"
        )
        assert forbidden.status_code == 403

        stored = await rows(
            "select id, content, idempotency_key, request_hash from messages where id = :id",
            id=message_id,
        )
        assert len(stored) == 1
        assert stored[0]["content"] == payload["content"]
        delivery_rows = await rows(
            "select id, status, attempts from message_deliveries where message_id = :id",
            id=message_id,
        )
        assert len(delivery_rows) == 1
        outbox_rows = await rows(
            "select id, event_type, status, attempts from outbox_events where payload_json->>'message_id' = :id",
            id=message_id,
        )
        assert len(outbox_rows) == 1
        assert outbox_rows[0]["event_type"] == "message.deliver.email"

        audits = await rows(
            "select action, result, metadata_json from audit_logs "
            "where action = 'school.message.sent' and resource_id = :id",
            id=message_id,
        )
        assert len(audits) == 1
        assert audits[0]["result"] == "success"
        audit_dump = json.dumps(audits[0]["metadata_json"], ensure_ascii=False)
        assert payload["content"] not in audit_dump
        assert "subject" not in audit_dump
        assert STUDENT_A_EMAIL not in audit_dump
        denied = await rows(
            "select action, result from audit_logs "
            "where action = 'school.message.send.denied' and result = 'denied'"
        )
        assert len(denied) >= 1


async def test_cross_tenant_recipient_rejected_with_rls_audit(env: MessageEnv) -> None:
    async with make_client() as client:
        headers_a = await login(client, ADMIN_A, SCHOOL_A)
        response = await _send_school(
            client,
            headers_a,
            _payload(env, receiver_id=str(env.student_b_id)),
            key="msg-cross-key-0001",
        )
        assert response.status_code == 404
        assert response.json()["detail"]["code"] == "MESSAGE_RECIPIENT_NOT_FOUND"
        denied = await rows(
            "select action, result, metadata_json from audit_logs "
            "where action = 'school.message.send.denied' and result = 'denied'"
        )
        assert len(denied) == 1
        assert denied[0]["metadata_json"]["code"] == "MESSAGE_RECIPIENT_NOT_FOUND"
        assert (await rows("select id from messages")) == []

        headers_b = await login(client, ADMIN_B, SCHOOL_B)
        response_b = await _send_school(
            client,
            headers_b,
            _payload(env, receiver_id=str(env.student_a_id)),
            key="msg-cross-key-0002",
        )
        assert response_b.status_code == 404

    # 直接用租户非超级用户连接验证 FORCE RLS：B 租户查不到 A 租户的任何消息数据
    async with make_client() as client:
        headers_a = await login(client, ADMIN_A, SCHOOL_A)
        created = await _send_school(
            client, headers_a, _payload(env), key="msg-rls-key-0001"
        )
        assert created.status_code == 201
    engine = make_test_engine("tenant")
    try:
        async with engine.connect() as conn:
            from sqlalchemy.ext.asyncio import AsyncSession

            async with AsyncSession(conn) as session:
                await prepare_tenant_context(session, env.tenant_a)
                count_a = await session.scalar(text("select count(*) from messages"))
                await session.rollback()
                await prepare_tenant_context(session, env.tenant_b)
                count_b = await session.scalar(text("select count(*) from messages"))
                await session.rollback()
        assert count_a == 1
        assert count_b == 0
    finally:
        await engine.dispose()


async def test_campus_student_peer_forbidden_and_thread_reply(env: MessageEnv) -> None:
    async with make_client() as client:
        student_headers = await login(client, STUDENT_A)
        peer = await client.post(
            f"{PREFIX}/campus/messages",
            headers={**student_headers, "Idempotency-Key": "msg-peer-key-0001"},
            json={"receiver_id": str(env.student_a2_id), "content": "同学你好"},
        )
        assert peer.status_code == 403
        assert peer.json()["detail"]["code"] == "MESSAGE_STUDENT_PEER_FORBIDDEN"
        denied = await rows(
            "select action, result from audit_logs "
            "where action = 'campus.message.send.denied' and result = 'denied'"
        )
        assert len(denied) == 1

        sent = await client.post(
            f"{PREFIX}/campus/messages",
            headers={**student_headers, **_idem("msg-campus-key-0001")},
            json={
                "receiver_id": str(env.teacher_a_id),
                "content": "老师好，我想请假。",
                "subject": "请假咨询",
            },
        )
        assert sent.status_code == 201, sent.text
        message = sent.json()
        assert message["channel"] == "TENANT"
        assert message["delivery"] is None
        thread_id = message["thread_id"]

        teacher_headers = await login(client, TEACHER_A)
        inbox = await client.get(f"{PREFIX}/campus/messages", headers=teacher_headers)
        assert inbox.status_code == 200
        assert any(item["id"] == message["id"] for item in inbox.json()["messages"])

        reply = await client.post(
            f"{PREFIX}/campus/messages",
            headers={**teacher_headers, **_idem("msg-campus-key-0002")},
            json={
                "receiver_id": str(env.student_a_id),
                "content": "收到，请在系统提交请假单。",
                "thread_id": thread_id,
            },
        )
        assert reply.status_code == 201, reply.text
        assert reply.json()["thread_id"] == thread_id

        mismatch = await client.post(
            f"{PREFIX}/campus/messages",
            headers={**teacher_headers, **_idem("msg-campus-key-0003")},
            json={
                "receiver_id": str(env.student_a2_id),
                "content": "不能在未参与的会话发消息",
                "thread_id": thread_id,
            },
        )
        assert mismatch.status_code == 403
        assert mismatch.json()["detail"]["code"] == "MESSAGE_THREAD_PARTICIPANT_MISMATCH"

        thread_rows = await rows(
            "select channel, source_tenant_id, tenant_id from message_threads where id = :id",
            id=thread_id,
        )
        assert len(thread_rows) == 1
        assert thread_rows[0]["channel"] == "TENANT"
        assert str(thread_rows[0]["source_tenant_id"]) == str(env.tenant_a)
        assert str(thread_rows[0]["tenant_id"]) == str(env.tenant_a)


async def test_read_idempotent_audit_and_no_email_delivery(env: MessageEnv) -> None:
    async with make_client() as client:
        admin_headers = await login(client, ADMIN_A)
        sent = await _send_school(
            client,
            admin_headers,
            _payload(env, receiver_id=str(env.teacher_a_id), content="请查看消息"),
            key="msg-read-key-0001",
        )
        assert sent.status_code == 201
        message_id = sent.json()["id"]

        teacher_headers = await login(client, TEACHER_A)
        inbox = await client.get(
            f"{PREFIX}/school/messages?box=inbox", headers=teacher_headers
        )
        assert inbox.status_code == 200
        assert inbox.json()["messages"][0]["read_at"] is None
        assert inbox.json()["messages"][0]["delivery"] is None

        read = await client.post(
            f"{PREFIX}/school/messages/{message_id}/read", headers=teacher_headers
        )
        assert read.status_code == 200, read.text
        first_read_at = read.json()["read_at"]
        assert first_read_at is not None
        assert read.json()["replayed"] is False

        repeat = await client.post(
            f"{PREFIX}/school/messages/{message_id}/read", headers=teacher_headers
        )
        assert repeat.status_code == 200
        assert repeat.json()["read_at"] == first_read_at
        assert repeat.json()["replayed"] is True
        reads = await rows(
            "select action, result from audit_logs where action = 'school.message.read'"
        )
        assert len(reads) == 1

        other_read = await client.post(
            f"{PREFIX}/school/messages/{message_id}/read", headers=admin_headers
        )
        assert other_read.status_code == 404
        assert other_read.json()["detail"]["code"] == "MESSAGE_NOT_FOUND"
        denied = await rows(
            "select action, result from audit_logs "
            "where action = 'school.message.read.denied' and result = 'denied'"
        )
        assert len(denied) == 1

        sent_box = await client.get(
            f"{PREFIX}/school/messages?box=sent", headers=admin_headers
        )
        assert sent_box.status_code == 200
        assert sent_box.json()["messages"][0]["delivery"]["status"] == "PENDING"

        bad_cursor = await client.get(
            f"{PREFIX}/school/messages?box=inbox&cursor=not-a-cursor",
            headers=teacher_headers,
        )
        assert bad_cursor.status_code == 400
        assert bad_cursor.json()["detail"]["code"] == "MESSAGE_CURSOR_INVALID"

        no_mail = await _send_school(
            client,
            admin_headers,
            _payload(env, receiver_id=str(env.teacher_nomail_id)),
            key="msg-nomail-key-0001",
        )
        assert no_mail.status_code == 201
        assert no_mail.json()["delivery"] is None
        nomail_deliveries = await rows(
            "select id from message_deliveries where message_id = :id",
            id=no_mail.json()["id"],
        )
        assert nomail_deliveries == []


async def test_platform_channel_isolation_and_reply_forbidden(env: MessageEnv) -> None:
    async with make_client() as client:
        platform_headers = await login_platform_operator(client)
        payload = {
            "tenant_id": str(env.tenant_a),
            "receiver_id": str(env.student_a_id),
            "content": "平台通知：系统将于周末维护。",
            "subject": "平台维护通知",
        }
        sent = await client.post(
            f"{PREFIX}/platform/messages",
            headers={**platform_headers, "Idempotency-Key": "msg-platform-key-0001"},
            json=payload,
        )
        assert sent.status_code == 201, sent.text
        message = sent.json()
        assert message["channel"] == "PLATFORM"
        assert message["sender_id"] is None
        assert message["sender_platform_id"] == str(env.platform_id)
        thread_id = message["thread_id"]

        thread_rows = await rows(
            "select channel, source_tenant_id, tenant_id, created_by_platform_id "
            "from message_threads where id = :id",
            id=thread_id,
        )
        assert len(thread_rows) == 1
        assert thread_rows[0]["channel"] == "PLATFORM"
        assert thread_rows[0]["source_tenant_id"] is None
        assert str(thread_rows[0]["created_by_platform_id"]) == str(env.platform_id)

        student_headers = await login(client, STUDENT_A, SCHOOL_A)
        campus = await client.get(f"{PREFIX}/campus/messages", headers=student_headers)
        assert campus.status_code == 200
        assert campus.json()["messages"][0]["channel"] == "PLATFORM"

        student_b_headers = await login(client, "msg-student-b", SCHOOL_B)
        campus_b = await client.get(f"{PREFIX}/campus/messages", headers=student_b_headers)
        assert campus_b.status_code == 200
        assert campus_b.json()["messages"] == []

        platform_list = await client.get(
            f"{PREFIX}/platform/messages?tenant_id={env.tenant_a}",
            headers=platform_headers,
        )
        assert platform_list.status_code == 200
        assert len(platform_list.json()["messages"]) == 1
        assert platform_list.json()["messages"][0]["id"] == message["id"]

        # 平台账号不能把消息发进租户内部 TENANT 线程（通道隔离 403 + 拒绝审计）
        admin_headers = await login(client, ADMIN_A, SCHOOL_A)
        internal = await _send_school(
            client,
            admin_headers,
            _payload(env, content="租户内部线程消息"),
            key="msg-platform-internal-0001",
        )
        assert internal.status_code == 201, internal.text
        internal_thread_id = internal.json()["thread_id"]
        isolation = await client.post(
            f"{PREFIX}/platform/messages",
            headers={**platform_headers, "Idempotency-Key": "msg-platform-key-0003"},
            json={**payload, "thread_id": internal_thread_id},
        )
        assert isolation.status_code == 403
        assert isolation.json()["detail"]["code"] == "MESSAGE_CHANNEL_ISOLATION_VIOLATION"
        isolation_denied = await rows(
            "select tenant_id, metadata_json from audit_logs "
            "where action = 'platform.message.send.denied' and result = 'denied' "
            "and metadata_json->>'code' = 'MESSAGE_CHANNEL_ISOLATION_VIOLATION'"
        )
        assert len(isolation_denied) == 1
        assert str(isolation_denied[0]["tenant_id"]) == str(env.tenant_a)
        assert isolation_denied[0]["metadata_json"]["target_tenant_id"] == str(env.tenant_a)

        # 平台发送者可重发 DEAD 邮件；非发送者平台账号 404 + 拒绝审计
        platform_delivery_id = message["delivery"]["id"]
        engine = make_test_engine("admin")
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "update message_deliveries set status='DEAD', attempts=4 "
                        "where id = :id"
                    ),
                    {"id": platform_delivery_id},
                )
        finally:
            await engine.dispose()
        platform_resend = await client.post(
            f"{PREFIX}/platform/messages/{message['id']}/deliveries/"
            f"{platform_delivery_id}/resend?tenant_id={env.tenant_a}",
            headers=platform_headers,
        )
        assert platform_resend.status_code == 200, platform_resend.text
        assert platform_resend.json()["delivery"]["status"] == "PENDING"
        platform_events = await rows(
            "select id from outbox_events where payload_json->>'message_id' = :id",
            id=message["id"],
        )
        assert len(platform_events) == 2
        platform_resend_audits = await rows(
            "select action, result from audit_logs where action = 'platform.message.resend'"
        )
        assert len(platform_resend_audits) == 1

        other_platform_headers = await login_platform_operator(client, PLATFORM_OTHER)
        other_resend = await client.post(
            f"{PREFIX}/platform/messages/{message['id']}/deliveries/"
            f"{platform_delivery_id}/resend?tenant_id={env.tenant_a}",
            headers=other_platform_headers,
        )
        assert other_resend.status_code == 404
        assert other_resend.json()["detail"]["code"] == "MESSAGE_NOT_FOUND"
        other_denied = await rows(
            "select tenant_id, metadata_json from audit_logs "
            "where action = 'platform.message.resend.denied' and result = 'denied' "
            "and metadata_json->>'code' = 'MESSAGE_NOT_FOUND'"
        )
        assert len(other_denied) == 1
        assert str(other_denied[0]["tenant_id"]) == str(env.tenant_a)
        assert other_denied[0]["metadata_json"]["target_tenant_id"] == str(env.tenant_a)

        reply = await _send_school(
            client,
            admin_headers,
            {
                "receiver_id": str(env.student_a_id),
                "content": "回复平台消息",
                "thread_id": thread_id,
            },
            key="msg-platform-reply-0001",
        )
        assert reply.status_code == 403
        assert reply.json()["detail"]["code"] == "MESSAGE_CHANNEL_REPLY_FORBIDDEN"
        denied = await rows(
            "select action, result from audit_logs "
            "where action = 'school.message.send.denied' and result = 'denied'"
        )
        assert len(denied) >= 1

        admin_b_headers = await login(client, ADMIN_B, SCHOOL_B)
        cross = await _send_school(
            client,
            admin_b_headers,
            _payload(env, receiver_id=str(env.student_a_id)),
            key="msg-platform-cross-0001",
        )
        assert cross.status_code == 404
        assert cross.json()["detail"]["code"] == "MESSAGE_RECIPIENT_NOT_FOUND"

        unknown_tenant = uuid4()
        bad_platform_tenant = await client.post(
            f"{PREFIX}/platform/messages",
            headers={**platform_headers, "Idempotency-Key": "msg-platform-key-0002"},
            json={**payload, "tenant_id": str(unknown_tenant)},
        )
        assert bad_platform_tenant.status_code == 404
        assert bad_platform_tenant.json()["detail"]["code"] == "MESSAGE_TENANT_NOT_FOUND"
        unknown_audits = await rows(
            "select tenant_id, metadata_json from audit_logs "
            "where action = 'platform.message.send.denied' and result = 'denied' "
            "and metadata_json->>'target_tenant_id' = :tid",
            tid=str(unknown_tenant),
        )
        assert len(unknown_audits) == 1
        assert unknown_audits[0]["tenant_id"] is None
        assert unknown_audits[0]["metadata_json"]["code"] == "MESSAGE_TENANT_NOT_FOUND"
        assert unknown_audits[0]["metadata_json"]["target_tenant_id"] == str(unknown_tenant)

        bad_list = await client.get(
            f"{PREFIX}/platform/messages?tenant_id={unknown_tenant}",
            headers=platform_headers,
        )
        assert bad_list.status_code == 404
        list_denied = await rows(
            "select tenant_id, metadata_json from audit_logs "
            "where action = 'platform.message.list.denied' and result = 'denied' "
            "and metadata_json->>'target_tenant_id' = :tid",
            tid=str(unknown_tenant),
        )
        assert len(list_denied) == 1
        assert list_denied[0]["tenant_id"] is None
        assert list_denied[0]["metadata_json"]["code"] == "MESSAGE_TENANT_NOT_FOUND"


async def test_outbox_retry_dead_resend_and_stale_recovery(env: MessageEnv) -> None:
    async with make_client() as client:
        admin_headers = await login(client, ADMIN_A)
        sent = await _send_school(
            client, admin_headers, _payload(env), key="msg-outbox-key-0001"
        )
        assert sent.status_code == 201, sent.text
        message_id = sent.json()["id"]
        delivery_id = sent.json()["delivery"]["id"]

        start = datetime.now(UTC) + timedelta(seconds=1)
        failing = FakeMailer(failures=10)
        summary = await dispatch_due_messages(mailer=failing, now=start)
        assert summary.retry == 1
        assert summary.sent == 0
        delivery_rows = await rows(
            "select status, attempts, next_retry_at, last_error from message_deliveries "
            "where id = :id",
            id=delivery_id,
        )
        assert delivery_rows[0]["status"] == "RETRY"
        assert delivery_rows[0]["attempts"] == 1
        assert delivery_rows[0]["next_retry_at"] > start
        assert "RuntimeError" in delivery_rows[0]["last_error"]
        assert "student-a@example.test" not in delivery_rows[0]["last_error"]
        assert "secret-body-marker" not in delivery_rows[0]["last_error"]
        event_rows = await rows(
            "select status, attempts, last_error from outbox_events "
            "where payload_json->>'message_id' = :id",
            id=message_id,
        )
        assert event_rows[0]["status"] == "RETRY"
        assert event_rows[0]["attempts"] == 1

        for step in range(1, 4):
            await dispatch_due_messages(
                mailer=failing, now=start + timedelta(minutes=10 * step)
            )
        dead = await rows(
            "select status, attempts, next_retry_at, last_error from message_deliveries "
            "where id = :id",
            id=delivery_id,
        )
        assert dead[0]["status"] == "DEAD"
        assert dead[0]["attempts"] == 4
        dead_events = await rows(
            "select status, attempts, processed_at from outbox_events "
            "where payload_json->>'message_id' = :id",
            id=message_id,
        )
        assert dead_events[0]["status"] == "DEAD"
        assert dead_events[0]["attempts"] == 4
        assert len(failing.calls) == 4
        assert failing.calls[0][0] == STUDENT_A_EMAIL
        assert "你好，请及时查看学校通知。" in failing.calls[0][2]

        # 站内信始终可见（站内信成功、邮件失败不影响）
        student_headers = await login(client, STUDENT_A)
        inbox = await client.get(f"{PREFIX}/campus/messages", headers=student_headers)
        assert inbox.status_code == 200
        assert len(inbox.json()["messages"]) == 1

        # 非发送者不能重发
        teacher_headers = await login(client, TEACHER_A)
        other_resend = await client.post(
            f"{PREFIX}/school/messages/{message_id}/deliveries/{delivery_id}/resend",
            headers=teacher_headers,
        )
        assert other_resend.status_code == 404
        assert other_resend.json()["detail"]["code"] == "MESSAGE_NOT_FOUND"

        resend = await client.post(
            f"{PREFIX}/school/messages/{message_id}/deliveries/{delivery_id}/resend",
            headers=admin_headers,
        )
        assert resend.status_code == 200, resend.text
        assert resend.json()["delivery"]["status"] == "PENDING"
        assert resend.json()["delivery"]["attempts"] == 0
        event_statuses = await rows(
            "select status from outbox_events "
            "where payload_json->>'message_id' = :id order by created_at, id",
            id=message_id,
        )
        assert sorted(row["status"] for row in event_statuses) == ["DEAD", "PENDING"]
        # 重发后未再次 DEAD 前重复重发 409
        repeat_resend = await client.post(
            f"{PREFIX}/school/messages/{message_id}/deliveries/{delivery_id}/resend",
            headers=admin_headers,
        )
        assert repeat_resend.status_code == 409
        assert repeat_resend.json()["detail"]["code"] == "MESSAGE_DELIVERY_NOT_DEAD"

        success = FakeMailer(failures=0)
        summary2 = await dispatch_due_messages(
            mailer=success, now=start + timedelta(minutes=60)
        )
        assert summary2.sent == 1
        final = await rows(
            "select status, attempts, sent_at from message_deliveries where id = :id",
            id=delivery_id,
        )
        assert final[0]["status"] == "SENT"
        assert final[0]["attempts"] == 1
        assert final[0]["sent_at"] is not None
        assert len(success.calls) == 1
        resend_audits = await rows(
            "select action, result from audit_logs where action = 'school.message.resend'"
        )
        assert len(resend_audits) == 1

        # 看门狗：把它条消息置为旧 SENDING，应在下一轮先恢复 RETRY 再成功发送
        stale = await _send_school(
            client,
            admin_headers,
            _payload(env, receiver_id=str(env.teacher_a_id), content="看门狗测试"),
            key="msg-outbox-key-0002",
        )
        assert stale.status_code == 201
        stale_message_id = stale.json()["id"]
        stale_delivery_id = stale.json()["delivery"]["id"]
        old_time = datetime.now(UTC) - timedelta(minutes=10)
        engine = make_test_engine("admin")
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "update outbox_events set status='SENDING', attempts=1, "
                        "updated_at=:old where payload_json->>'message_id' = :mid"
                    ),
                    {"old": old_time, "mid": stale_message_id},
                )
                await conn.execute(
                    text(
                        "update message_deliveries set status='SENDING', attempts=1 "
                        "where id = :did"
                    ),
                    {"did": stale_delivery_id},
                )
        finally:
            await engine.dispose()
        watchdog = FakeMailer(failures=0)
        summary3 = await dispatch_due_messages(
            mailer=watchdog, now=datetime.now(UTC), limit=50
        )
        assert summary3.recovered == 1
        assert summary3.sent >= 1
        recovered = await rows(
            "select status, attempts from message_deliveries where id = :id",
            id=stale_delivery_id,
        )
        assert recovered[0]["status"] == "SENT"
        assert recovered[0]["attempts"] == 2

    # 确认无正文/邮箱进入投递错误字段
    errors = await rows(
        "select last_error from message_deliveries where last_error is not null"
    )
    for row in errors:
        assert "secret-body-marker" not in row["last_error"]
        assert "@example.test" not in row["last_error"]


async def test_concurrent_same_key_send_converges(env: MessageEnv) -> None:
    async with make_client() as client1, make_client() as client2:
        headers = await login(client1, ADMIN_A)
        payload = _payload(env, content="并发同键同载荷")
        first, second = await asyncio.gather(
            _send_school(client1, headers, payload, key="msg-concurrent-same-0001"),
            _send_school(client2, headers, payload, key="msg-concurrent-same-0001"),
        )
        assert first.status_code in (200, 201), first.text
        assert second.status_code in (200, 201), second.text
        assert sorted([first.status_code, second.status_code]) == [200, 201]
        assert first.json()["id"] == second.json()["id"]
        assert sorted([first.json()["replayed"], second.json()["replayed"]]) == [
            False,
            True,
        ]
        message_id = first.json()["id"]
        assert len(
            await rows(
                "select id from messages where idempotency_key = :key",
                key="msg-concurrent-same-0001",
            )
        ) == 1
        assert len(
            await rows(
                "select id from message_deliveries where message_id = :id",
                id=message_id,
            )
        ) == 1
        assert len(
            await rows(
                "select id from outbox_events where payload_json->>'message_id' = :id",
                id=message_id,
            )
        ) == 1
        assert len(
            await rows(
                "select event_id from audit_logs where action = 'school.message.sent' "
                "and resource_id = :id",
                id=message_id,
            )
        ) == 1

        payload_a = _payload(env, content="并发同键异载荷 A")
        payload_b = _payload(env, content="并发同键异载荷 B")
        ra, rb = await asyncio.gather(
            _send_school(client1, headers, payload_a, key="msg-concurrent-diff-0001"),
            _send_school(client2, headers, payload_b, key="msg-concurrent-diff-0001"),
        )
        assert sorted([ra.status_code, rb.status_code]) == [201, 409]
        conflict = ra if ra.status_code == 409 else rb
        assert conflict.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"
        assert len(
            await rows(
                "select id from messages where idempotency_key = :key",
                key="msg-concurrent-diff-0001",
            )
        ) == 1
        denied = await rows(
            "select event_id from audit_logs where action = 'school.message.send.denied' "
            "and result = 'denied' "
            "and metadata_json->>'code' = 'IDEMPOTENCY_KEY_REUSED'"
        )
        assert len(denied) == 1


async def test_db_session_rls_repository_isolation(env: MessageEnv) -> None:
    async with make_client() as client:
        headers = await login(client, ADMIN_A)
        created = await _send_school(
            client, headers, _payload(env, receiver_id=str(env.teacher_a_id)), key="msg-rls-key-0002"
        )
        assert created.status_code == 201
    async with db_session(tenant_id=env.tenant_b) as session:
        result = await session.execute(select(MessageDelivery.id))
        assert result.scalars().all() == []
        result_outbox = await session.execute(select(OutboxEvent.id))
        assert result_outbox.scalars().all() == []