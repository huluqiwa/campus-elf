"""BS-M5-01（MSG-01/02/03/04）：消息站内信成功、邮件失败重试/死信/重发、通道与租户隔离。"""

import json
import os
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta

import pytest

from app.messaging.dispatch import dispatch_due_messages
from tests.support.db import upgrade_test_database
from tests.support.dsn import assert_test_database_dsn
from tests.support.message_env import (
    ADMIN_A,
    ADMIN_B,
    SCHOOL_A,
    SCHOOL_B,
    STUDENT_A,
    STUDENT_B,
    MessageEnv,
    login,
    login_platform_operator,
    make_client,
    message_env,
    rows,
)

pytestmark = [pytest.mark.business]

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
    def __init__(self, failures: int = 0) -> None:
        self.failures = failures
        self.calls: list[tuple[str, str, str]] = []

    async def send(self, *, to: str, subject: str, body: str) -> None:
        self.calls.append((to, subject, body))
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError(f"550 {to} temporary failure")


async def test_bs_m5_01_in_app_success_email_retry_dead_resend(env: MessageEnv) -> None:
    """Given 发送消息且 SMTP 故障；When 站内信落库、worker 重试 4 次进死信后人工重发；
    Then 站内信始终可见、邮件最终成功、审计无正文/邮箱。"""

    async with make_client() as client:
        admin_headers = await login(client, ADMIN_A, SCHOOL_A)
        student_headers = await login(client, STUDENT_A, SCHOOL_A)
        sent = await client.post(
            f"{PREFIX}/school/messages",
            headers={**admin_headers, "Idempotency-Key": "bs-msg-send-key-0001"},
            json={
                "receiver_id": str(env.student_a_id),
                "content": "BS-28 测试消息正文-marker",
                "subject": "BS-28 通知",
            },
        )
        assert sent.status_code == 201, sent.text
        message_id = sent.json()["id"]
        delivery_id = sent.json()["delivery"]["id"]
        assert sent.json()["delivery"]["status"] == "PENDING"

        inbox = await client.get(f"{PREFIX}/campus/messages", headers=student_headers)
        assert inbox.status_code == 200
        assert [item["id"] for item in inbox.json()["messages"]] == [message_id]

        start = datetime.now(UTC) + timedelta(seconds=1)
        failing = FakeMailer(failures=10)
        for step in range(4):
            await dispatch_due_messages(
                mailer=failing, now=start + timedelta(minutes=10 * step)
            )
        dead = await rows(
            "select status, attempts, last_error from message_deliveries where id = :id",
            id=delivery_id,
        )
        assert dead[0]["status"] == "DEAD"
        assert dead[0]["attempts"] == 4
        assert "marker" not in dead[0]["last_error"]
        assert "@example.test" not in dead[0]["last_error"]
        assert len(failing.calls) == 4
        # 站内信不受邮件死信影响
        inbox_after_dead = await client.get(
            f"{PREFIX}/campus/messages", headers=student_headers
        )
        assert inbox_after_dead.json()["messages"][0]["content"] == "BS-28 测试消息正文-marker"

        sent_box = await client.get(
            f"{PREFIX}/school/messages?box=sent", headers=admin_headers
        )
        assert sent_box.status_code == 200
        assert sent_box.json()["messages"][0]["delivery"]["status"] == "DEAD"

        resend = await client.post(
            f"{PREFIX}/school/messages/{message_id}/deliveries/{delivery_id}/resend",
            headers=admin_headers,
        )
        assert resend.status_code == 200, resend.text
        assert resend.json()["delivery"]["status"] == "PENDING"
        success = FakeMailer(failures=0)
        summary = await dispatch_due_messages(
            mailer=success, now=datetime.now(UTC) + timedelta(hours=2)
        )
        assert summary.sent >= 1
        final = await rows(
            "select status, attempts, sent_at from message_deliveries where id = :id",
            id=delivery_id,
        )
        assert final[0]["status"] == "SENT"
        assert final[0]["attempts"] == 1
        assert final[0]["sent_at"] is not None
        assert len(success.calls) == 1
        assert success.calls[0][0] == "student-a@example.test"
        assert "BS-28 测试消息正文-marker" in success.calls[0][2]

        audits = await rows(
            "select action, result, metadata_json from audit_logs "
            "where resource_id = :id order by created_at",
            id=message_id,
        )
        actions = [row["action"] for row in audits]
        assert "school.message.sent" in actions
        assert "school.message.resend" in actions
        for row in audits:
            dump = json.dumps(row["metadata_json"], ensure_ascii=False)
            assert "BS-28 测试消息正文-marker" not in dump
            assert "student-a@example.test" not in dump


async def test_bs_m5_01_channel_and_tenant_isolation(env: MessageEnv) -> None:
    """Given 平台与小/租户账号；When 平台发消息、租户试图回复/跨租直发；
    Then 校方看到 PLATFORM 通道、不能回复、跨租直发 404 且写拒绝审计。"""

    async with make_client() as client:
        platform_headers = await login_platform_operator(client)
        platform_sent = await client.post(
            f"{PREFIX}/platform/messages",
            headers={**platform_headers, "Idempotency-Key": "bs-platform-key-0001"},
            json={
                "tenant_id": str(env.tenant_a),
                "receiver_id": str(env.admin_a_id),
                "content": "平台运营通知",
                "subject": "平台公告",
            },
        )
        assert platform_sent.status_code == 201, platform_sent.text
        platform_thread_id = platform_sent.json()["thread_id"]

        admin_a_headers = await login(client, ADMIN_A, SCHOOL_A)
        school_inbox = await client.get(
            f"{PREFIX}/school/messages?box=inbox", headers=admin_a_headers
        )
        assert school_inbox.status_code == 200
        assert school_inbox.json()["messages"][0]["channel"] == "PLATFORM"
        assert school_inbox.json()["messages"][0]["content"] == "平台运营通知"

        reply = await client.post(
            f"{PREFIX}/school/messages",
            headers={**admin_a_headers, "Idempotency-Key": "bs-platform-reply-0001"},
            json={
                "receiver_id": str(env.teacher_a_id),
                "content": "试图回复平台",
                "thread_id": platform_thread_id,
            },
        )
        assert reply.status_code == 403
        assert reply.json()["detail"]["code"] == "MESSAGE_CHANNEL_REPLY_FORBIDDEN"

        cross = await client.post(
            f"{PREFIX}/school/messages",
            headers={**admin_a_headers, "Idempotency-Key": "bs-cross-send-0001"},
            json={
                "receiver_id": str(env.student_b_id),
                "content": "跨租户直发尝试",
            },
        )
        assert cross.status_code == 404
        assert cross.json()["detail"]["code"] == "MESSAGE_RECIPIENT_NOT_FOUND"
        denied = await rows(
            "select action, result from audit_logs "
            "where action = 'school.message.send.denied' and result = 'denied'"
        )
        assert len(denied) >= 1
        # 另一租户看不到 A 租户的平台消息
        admin_b_headers = await login(client, ADMIN_B, SCHOOL_B)
        school_b_inbox = await client.get(
            f"{PREFIX}/school/messages?box=inbox", headers=admin_b_headers
        )
        assert school_b_inbox.status_code == 200
        assert school_b_inbox.json()["messages"] == []

        student_b_headers = await login(client, STUDENT_B, SCHOOL_B)
        campus_b = await client.get(f"{PREFIX}/campus/messages", headers=student_b_headers)
        assert campus_b.status_code == 200
        assert campus_b.json()["messages"] == []