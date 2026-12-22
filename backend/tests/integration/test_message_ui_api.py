"""M5-MSG-UI 后端集成：消息展示姓名与收件人候选搜索（真实 PG + RLS）。"""

import os
from collections.abc import AsyncIterator, Iterator

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from app.db.session import db_session
from app.messaging.service import create_system_message_in_session
from tests.support.auth import seed_tenant_user
from tests.support.db import make_test_engine, upgrade_test_database
from tests.support.dsn import assert_test_database_dsn
from tests.support.message_env import (
    ADMIN_A,
    ADMIN_B,
    NO_PERM_A,
    PASSWORD,
    SCHOOL_A,
    SCHOOL_B,
    SCHOOL_PERMS,
    STUDENT_A,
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


async def _exec(sql: str, **params: object) -> None:
    engine = make_test_engine("admin")
    try:
        async with engine.begin() as conn:
            await conn.execute(text(sql), params)
    finally:
        await engine.dispose()


async def _set_display_name(login_id: str, display_name: str | None) -> None:
    await _exec(
        "update users set display_name = :display_name where login_id = :login_id",
        display_name=display_name,
        login_id=login_id,
    )


async def _send_school(
    client: AsyncClient,
    headers: dict[str, str],
    receiver_id: str,
    *,
    key: str,
    subject: str = "测试主题",
    content: str = "测试正文",
) -> dict[str, object]:
    response = await client.post(
        f"{PREFIX}/school/messages",
        headers={**headers, "Idempotency-Key": key},
        json={"receiver_id": receiver_id, "subject": subject, "content": content},
    )
    assert response.status_code == 201, response.text
    payload: dict[str, object] = response.json()
    return payload


async def test_message_display_names_across_school_campus_system_and_platform(
    env: MessageEnv,
) -> None:
    await _set_display_name(ADMIN_A, "管理员张")
    await _set_display_name(TEACHER_A, "李老师")
    await _set_display_name(STUDENT_A, "王小明")
    await _set_display_name("msg-student-a2", "赵匿名")

    async with make_client() as client:
        admin_headers = await login(client, ADMIN_A, SCHOOL_A)
        sent = await _send_school(
            client, admin_headers, str(env.teacher_a_id), key="msg-ui-name-0001"
        )
        assert sent["sender_display_name"] == "管理员张"
        assert sent["receiver_display_name"] == "李老师"
        message_id = str(sent["id"])

        anonymous_receiver = await _send_school(
            client, admin_headers, str(env.student_a2_id), key="msg-ui-name-0002"
        )
        assert anonymous_receiver["receiver_display_name"] == "赵匿名"

        # 收件人后续被匿名化（display_name 清空、状态 deleted）：已发消息不再回传姓名。
        await _exec(
            "update users set display_name = null, status = 'deleted', "
            "login_id = 'anon-test-student-a2' where id = :user_id",
            user_id=env.student_a2_id,
        )

        teacher_headers = await login(client, TEACHER_A, SCHOOL_A)
        inbox = await client.get(
            f"{PREFIX}/school/messages?box=inbox", headers=teacher_headers
        )
        assert inbox.status_code == 200, inbox.text
        inbox_item = next(
            item for item in inbox.json()["messages"] if item["id"] == message_id
        )
        assert inbox_item["sender_display_name"] == "管理员张"
        assert inbox_item["receiver_display_name"] == "李老师"
        assert inbox_item["read_at"] is None

        read = await client.post(
            f"{PREFIX}/school/messages/{message_id}/read", headers=teacher_headers
        )
        assert read.status_code == 200, read.text
        assert read.json()["sender_display_name"] == "管理员张"
        assert read.json()["receiver_display_name"] == "李老师"
        assert read.json()["read_at"] is not None

        sent_box = await client.get(
            f"{PREFIX}/school/messages?box=sent", headers=admin_headers
        )
        assert sent_box.status_code == 200, sent_box.text
        sent_item = next(
            item for item in sent_box.json()["messages"] if item["id"] == message_id
        )
        assert sent_item["sender_display_name"] == "管理员张"
        assert sent_item["receiver_display_name"] == "李老师"
        assert sent_item["delivery"]["status"] == "PENDING"
        anonymous_item = next(
            item
            for item in sent_box.json()["messages"]
            if item["id"] == anonymous_receiver["id"]
        )
        assert anonymous_item["receiver_display_name"] is None

        # 系统消息：发送者为空，收件人仍带显示名。
        async with db_session(tenant_id=env.tenant_a) as session:
            system_message, _ = await create_system_message_in_session(
                session,
                tenant_id=env.tenant_a,
                receiver_id=env.teacher_a_id,
                content="您有新的审批待办，请及时处理。",
                subject="审批待办",
                idempotency_key="msg-ui-system-0001",
                template_code="APPROVAL_TODO",
            )
            await session.commit()
            system_id = str(system_message.id)

        teacher_system_inbox = await client.get(
            f"{PREFIX}/school/messages?box=inbox", headers=teacher_headers
        )
        system_item = next(
            item
            for item in teacher_system_inbox.json()["messages"]
            if item["id"] == system_id
        )
        assert system_item["sender_id"] is None
        assert system_item["sender_platform_id"] is None
        assert system_item["sender_display_name"] is None
        assert system_item["receiver_display_name"] == "李老师"
        assert system_item["template_code"] == "APPROVAL_TODO"

        # 平台消息：sender_id 为空但 sender_platform_id 非空，发送人姓名不下发。
        platform_headers = await login_platform_operator(client)
        platform_sent = await client.post(
            f"{PREFIX}/platform/messages",
            headers={**platform_headers, "Idempotency-Key": "msg-ui-platform-0001"},
            json={
                "tenant_id": str(env.tenant_a),
                "receiver_id": str(env.student_a_id),
                "subject": "平台通知",
                "content": "平台维护通知正文",
            },
        )
        assert platform_sent.status_code == 201, platform_sent.text
        platform_body = platform_sent.json()
        assert platform_body["channel"] == "PLATFORM"
        assert platform_body["sender_id"] is None
        assert platform_body["sender_platform_id"] == str(env.platform_id)
        assert platform_body["sender_display_name"] is None
        assert platform_body["receiver_display_name"] == "王小明"

        student_headers = await login(client, STUDENT_A, SCHOOL_A)
        campus = await client.get(f"{PREFIX}/campus/messages", headers=student_headers)
        assert campus.status_code == 200, campus.text
        campus_item = next(
            item
            for item in campus.json()["messages"]
            if item["id"] == platform_body["id"]
        )
        assert campus_item["channel"] == "PLATFORM"
        assert campus_item["sender_id"] is None
        assert campus_item["sender_platform_id"] == str(env.platform_id)
        assert campus_item["sender_display_name"] is None
        assert campus_item["receiver_display_name"] == "王小明"

        # 跨租隔离：B 校账号看不到 A 校消息，也不会拿到 A 校用户姓名。
        admin_b_headers = await login(client, ADMIN_B, SCHOOL_B)
        inbox_b = await client.get(
            f"{PREFIX}/school/messages?box=inbox", headers=admin_b_headers
        )
        assert inbox_b.status_code == 200
        assert inbox_b.json()["messages"] == []


async def test_recipient_candidates_permission_filtering_search_and_no_audit(
    env: MessageEnv,
) -> None:
    for login_id, display_name in (
        (ADMIN_A, "AliSelf"),
        (TEACHER_A, "Alice"),
        ("msg-teacher-nomail", "Bob"),
        (STUDENT_A, "Carol%_Test"),
        ("msg-student-a2", "Dave_Test"),
        (NO_PERM_A, "Eve\\Test"),
        (ADMIN_B, "Alicia"),
        ("msg-student-b", "AliceB"),
    ):
        await _set_display_name(login_id, display_name)
    await _exec(
        "update users set status = 'disabled' where login_id = :login_id",
        login_id="msg-student-a2",
    )

    async with make_client() as client:
        admin_headers = await login(client, ADMIN_A, SCHOOL_A)
        audits_before = await rows(
            "select count(*)::int as total from audit_logs where tenant_id = :tenant_id",
            tenant_id=env.tenant_a,
        )

        all_candidates = await client.get(
            f"{PREFIX}/school/messages/recipient-candidates", headers=admin_headers
        )
        assert all_candidates.status_code == 200, all_candidates.text
        body = all_candidates.json()
        assert body["has_more"] is False
        assert [item["display_name"] for item in body["items"]] == [
            "Alice",
            "Bob",
            "Carol%_Test",
            "Eve\\Test",
        ]
        assert all(set(item.keys()) == {"id", "display_name"} for item in body["items"])
        assert str(env.admin_a_id) not in {item["id"] for item in body["items"]}
        assert str(env.student_a2_id) not in {item["id"] for item in body["items"]}
        assert str(env.admin_b_id) not in {item["id"] for item in body["items"]}
        assert str(env.student_b_id) not in {item["id"] for item in body["items"]}

        limited = await client.get(
            f"{PREFIX}/school/messages/recipient-candidates?limit=2",
            headers=admin_headers,
        )
        assert limited.status_code == 200, limited.text
        assert [item["display_name"] for item in limited.json()["items"]] == [
            "Alice",
            "Bob",
        ]
        assert limited.json()["has_more"] is True

        searched = await client.get(
            f"{PREFIX}/school/messages/recipient-candidates?q=%20%20ali%20%20",
            headers=admin_headers,
        )
        assert searched.status_code == 200, searched.text
        assert [item["display_name"] for item in searched.json()["items"]] == ["Alice"]
        assert searched.json()["has_more"] is False

        percent = await client.get(
            f"{PREFIX}/school/messages/recipient-candidates?q=%25",
            headers=admin_headers,
        )
        assert percent.status_code == 200, percent.text
        assert [item["display_name"] for item in percent.json()["items"]] == [
            "Carol%_Test"
        ]

        underscore = await client.get(
            f"{PREFIX}/school/messages/recipient-candidates?q=_",
            headers=admin_headers,
        )
        assert underscore.status_code == 200, underscore.text
        assert [item["display_name"] for item in underscore.json()["items"]] == [
            "Carol%_Test"
        ]

        backslash = await client.get(
            f"{PREFIX}/school/messages/recipient-candidates?q=%5C",
            headers=admin_headers,
        )
        assert backslash.status_code == 200, backslash.text
        assert [item["display_name"] for item in backslash.json()["items"]] == [
            "Eve\\Test"
        ]

        # q 按去首尾空白后的长度校验：50 字 + 前后空白应允许。
        trimmed_50 = await client.get(
            f"{PREFIX}/school/messages/recipient-candidates?q=%20%20{'a' * 50}%20%20",
            headers=admin_headers,
        )
        assert trimmed_50.status_code == 200, trimmed_50.text
        assert trimmed_50.json() == {"items": [], "has_more": False}

        too_long_q = await client.get(
            f"{PREFIX}/school/messages/recipient-candidates?q=" + "a" * 51,
            headers=admin_headers,
        )
        assert too_long_q.status_code == 422
        assert too_long_q.json()["detail"] == {
            "code": "MESSAGE_CANDIDATE_QUERY_INVALID",
            "message": "搜索词不能超过 50 个字符",
            "field": "q",
        }
        bad_limit = await client.get(
            f"{PREFIX}/school/messages/recipient-candidates?limit=51",
            headers=admin_headers,
        )
        assert bad_limit.status_code == 422

        audits_after = await rows(
            "select count(*)::int as total from audit_logs where tenant_id = :tenant_id",
            tenant_id=env.tenant_a,
        )
        assert audits_after[0]["total"] == audits_before[0]["total"]

        student_headers = await login(client, STUDENT_A, SCHOOL_A)
        forbidden = await client.get(
            f"{PREFIX}/school/messages/recipient-candidates", headers=student_headers
        )
        assert forbidden.status_code == 403

        no_perm_headers = await login(client, NO_PERM_A, SCHOOL_A)
        forbidden_no_perm = await client.get(
            f"{PREFIX}/school/messages/recipient-candidates",
            headers=no_perm_headers,
        )
        assert forbidden_no_perm.status_code == 403

        # 停用/保留期只读/已删除账号均不作为候选；空显示名排最后（NULLS LAST）。
        await _exec(
            "update users set status = 'retention_readonly' where login_id = :login_id",
            login_id=TEACHER_A,
        )
        await _exec(
            "update users set status = 'deleted' where login_id = :login_id",
            login_id=NO_PERM_A,
        )
        await _exec(
            "update users set display_name = null where login_id = :login_id",
            login_id="msg-teacher-nomail",
        )
        after_status_changes = await client.get(
            f"{PREFIX}/school/messages/recipient-candidates", headers=admin_headers
        )
        assert after_status_changes.status_code == 200, after_status_changes.text
        assert after_status_changes.json() == {
            "items": [
                {"id": str(env.student_a_id), "display_name": "Carol%_Test"},
                {"id": str(env.teacher_nomail_id), "display_name": None},
            ],
            "has_more": False,
        }


async def test_student_sender_candidates_exclude_student_receivers(
    env: MessageEnv,
) -> None:
    """持 school.message.send 的学生（自定义角色）看不到学生候选，与发送规则一致。"""

    engine = make_test_engine("admin")
    try:
        _, student_sender_id = await seed_tenant_user(
            engine,
            school_code=SCHOOL_A,
            login_id="msg-student-sender",
            password=PASSWORD,
            user_type="student",
            email="student-sender@example.test",
            permissions=SCHOOL_PERMS,
            scope_types=("self",),
        )
    finally:
        await engine.dispose()
    await _set_display_name("msg-student-sender", "发送者学生")
    await _set_display_name(STUDENT_A, "同学甲")
    await _set_display_name(TEACHER_A, "李老师")

    async with make_client() as client:
        headers = await login(client, "msg-student-sender", SCHOOL_A)
        response = await client.get(
            f"{PREFIX}/school/messages/recipient-candidates", headers=headers
        )
        assert response.status_code == 200, response.text
        body = response.json()
        ids = {item["id"] for item in body["items"]}
        names = {item["display_name"] for item in body["items"]}
        assert str(student_sender_id) not in ids
        assert str(env.student_a_id) not in ids
        assert "同学甲" not in names
        assert str(env.teacher_a_id) in ids
        assert "李老师" in names