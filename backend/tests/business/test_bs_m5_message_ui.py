"""BS-M5-MSG-UI 业务场景：消息中心展示姓名、自动已读、发件箱投递与 C 端只读收件箱。"""

import os
from collections.abc import AsyncIterator, Iterator

import pytest
from sqlalchemy import text

from app.db.session import db_session
from app.messaging.service import create_system_message_in_session
from tests.support.db import make_test_engine, upgrade_test_database
from tests.support.dsn import assert_test_database_dsn
from tests.support.message_env import (
    ADMIN_A,
    SCHOOL_A,
    STUDENT_A,
    TEACHER_A,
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


async def _exec(sql: str, **params: object) -> None:
    engine = make_test_engine("admin")
    try:
        async with engine.begin() as conn:
            await conn.execute(text(sql), params)
    finally:
        await engine.dispose()


async def _set_display_name(login_id: str, display_name: str) -> None:
    await _exec(
        "update users set display_name = :display_name where login_id = :login_id",
        display_name=display_name,
        login_id=login_id,
    )


async def test_bs_m5_message_ui_send_candidates_read_and_campus_readonly(
    env: MessageEnv,
) -> None:
    """Given 管理员通过收件人搜索发消息；When 教师打开消息已读、学生查看 C 端收件箱；
    Then 姓名/未读已读/发件箱投递/系统与平台消息字段/审计/租户边界均正确。"""

    await _set_display_name(ADMIN_A, "管理员张")
    await _set_display_name(TEACHER_A, "李老师")
    await _set_display_name(STUDENT_A, "王小明")

    async with make_client() as client:
        admin_headers = await login(client, ADMIN_A, SCHOOL_A)

        candidates = await client.get(
            f"{PREFIX}/school/messages/recipient-candidates?q=%E6%9D%8E", headers=admin_headers
        )
        assert candidates.status_code == 200, candidates.text
        assert candidates.json()["items"] == [
            {"id": str(env.teacher_a_id), "display_name": "李老师"}
        ]

        sent = await client.post(
            f"{PREFIX}/school/messages",
            headers={**admin_headers, "Idempotency-Key": "bs-msg-ui-send-0001"},
            json={
                "receiver_id": str(env.teacher_a_id),
                "subject": "校务通知",
                "content": "请李老师查看本周校务安排。",
            },
        )
        assert sent.status_code == 201, sent.text
        sent_body = sent.json()
        message_id = sent_body["id"]
        assert sent_body["sender_display_name"] == "管理员张"
        assert sent_body["receiver_display_name"] == "李老师"
        assert sent_body["delivery"]["status"] == "PENDING"

        # 教师收件箱：未读、发送人姓名；打开后调用已读。
        teacher_headers = await login(client, TEACHER_A, SCHOOL_A)
        inbox = await client.get(
            f"{PREFIX}/school/messages?box=inbox", headers=teacher_headers
        )
        assert inbox.status_code == 200, inbox.text
        inbox_item = inbox.json()["messages"][0]
        assert inbox_item["id"] == message_id
        assert inbox_item["sender_display_name"] == "管理员张"
        assert inbox_item["receiver_display_name"] == "李老师"
        assert inbox_item["read_at"] is None

        read = await client.post(
            f"{PREFIX}/school/messages/{message_id}/read", headers=teacher_headers
        )
        assert read.status_code == 200, read.text
        assert read.json()["read_at"] is not None
        assert read.json()["sender_display_name"] == "管理员张"
        repeated = await client.post(
            f"{PREFIX}/school/messages/{message_id}/read", headers=teacher_headers
        )
        assert repeated.status_code == 200
        assert repeated.json()["replayed"] is True

        read_rows = await rows(
            "select read_at from messages where id = :id", id=message_id
        )
        assert read_rows[0]["read_at"] is not None
        read_audits = await rows(
            "select action, result from audit_logs where action = 'school.message.read'"
        )
        assert len(read_audits) == 1
        assert read_audits[0]["result"] == "success"

        # 管理员发件箱：收件人姓名与投递状态。
        sent_box = await client.get(
            f"{PREFIX}/school/messages?box=sent", headers=admin_headers
        )
        assert sent_box.status_code == 200, sent_box.text
        sent_item = sent_box.json()["messages"][0]
        assert sent_item["id"] == message_id
        assert sent_item["receiver_display_name"] == "李老师"
        assert sent_item["delivery"]["status"] == "PENDING"

        # 死信重发：真实响应契约是 {delivery: {...}}；重发后 DEAD→PENDING、尝试次数归零并写审计。
        delivery_id = sent_body["delivery"]["id"]
        await _exec(
            "update message_deliveries set status = 'DEAD', attempts = 4 where id = :id",
            id=delivery_id,
        )
        resend = await client.post(
            f"{PREFIX}/school/messages/{message_id}/deliveries/{delivery_id}/resend",
            headers=admin_headers,
        )
        assert resend.status_code == 200, resend.text
        resend_body = resend.json()
        assert set(resend_body) == {"delivery"}
        assert resend_body["delivery"]["id"] == delivery_id
        assert resend_body["delivery"]["status"] == "PENDING"
        assert resend_body["delivery"]["attempts"] == 0
        delivery_rows = await rows(
            "select status, attempts from message_deliveries where id = :id",
            id=delivery_id,
        )
        assert delivery_rows[0]["status"] == "PENDING"
        assert delivery_rows[0]["attempts"] == 0
        resend_audits = await rows(
            "select action, result from audit_logs "
            "where action = 'school.message.resend' and resource_id = :id",
            id=message_id,
        )
        assert len(resend_audits) == 1
        assert resend_audits[0]["result"] == "success"

        # 系统消息（审批待办）与平台消息都进入教师/学生收件箱，字段可区分。
        async with db_session(tenant_id=env.tenant_a) as session:
            system_message, _ = await create_system_message_in_session(
                session,
                tenant_id=env.tenant_a,
                receiver_id=env.student_a_id,
                subject="审批进度",
                content="您的申请已有新的处理进度，请查看。",
                idempotency_key="bs-msg-ui-system-0001",
                template_code="APPROVAL_APPROVED",
            )
            await session.commit()
            system_id = str(system_message.id)

        platform_headers = await login_platform_operator(client)
        platform_sent = await client.post(
            f"{PREFIX}/platform/messages",
            headers={**platform_headers, "Idempotency-Key": "bs-msg-ui-platform-0001"},
            json={
                "tenant_id": str(env.tenant_a),
                "receiver_id": str(env.student_a_id),
                "subject": "平台通知",
                "content": "平台维护通知正文",
            },
        )
        assert platform_sent.status_code == 201, platform_sent.text
        platform_id = platform_sent.json()["id"]

        admin_to_student = await client.post(
            f"{PREFIX}/school/messages",
            headers={**admin_headers, "Idempotency-Key": "bs-msg-ui-send-0002"},
            json={
                "receiver_id": str(env.student_a_id),
                "subject": "校内通知",
                "content": "请查看校内通知正文。",
            },
        )
        assert admin_to_student.status_code == 201, admin_to_student.text
        tenant_message_id = admin_to_student.json()["id"]

        student_headers = await login(client, STUDENT_A, SCHOOL_A)
        campus_inbox = await client.get(
            f"{PREFIX}/campus/messages", headers=student_headers
        )
        assert campus_inbox.status_code == 200, campus_inbox.text
        campus_messages = {item["id"]: item for item in campus_inbox.json()["messages"]}
        assert set(campus_messages) == {system_id, platform_id, tenant_message_id}

        system_item = campus_messages[system_id]
        assert system_item["sender_id"] is None
        assert system_item["sender_platform_id"] is None
        assert system_item["sender_display_name"] is None
        assert system_item["receiver_display_name"] == "王小明"
        assert system_item["template_code"] == "APPROVAL_APPROVED"
        assert system_item["read_at"] is None

        platform_item = campus_messages[platform_id]
        assert platform_item["channel"] == "PLATFORM"
        assert platform_item["sender_id"] is None
        assert platform_item["sender_platform_id"] == str(env.platform_id)
        assert platform_item["sender_display_name"] is None
        assert platform_item["receiver_display_name"] == "王小明"

        tenant_item = campus_messages[tenant_message_id]
        assert tenant_item["channel"] == "TENANT"
        assert tenant_item["sender_display_name"] == "管理员张"
        assert tenant_item["receiver_display_name"] == "王小明"
        assert tenant_item["read_at"] is None

        # C 端只读：不存在 C 端已读接口，也不产生 C 端已读审计。
        campus_read = await client.post(
            f"{PREFIX}/campus/messages/{tenant_message_id}/read",
            headers=student_headers,
        )
        assert campus_read.status_code in (404, 405)
        student_read_audits = await rows(
            "select action from audit_logs where action = 'school.message.read' "
            "and actor_id = :actor_id",
            actor_id=env.student_a_id,
        )
        assert student_read_audits == []