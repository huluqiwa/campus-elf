"""M5-MSG-01/04 消息中心单元测试（不依赖数据库）。"""

import pytest

from app.messaging.dispatch import _safe_subject
from app.messaging.service import (
    MAX_EMAIL_ATTEMPTS,
    MessageError,
    message_fingerprint,
    normalize_message_content,
    normalize_subject,
    retry_delay_seconds,
    safe_delivery_error,
)


def test_content_validation_trims_and_limits_codepoints() -> None:
    assert normalize_message_content("  你好  ") == "你好"
    assert normalize_message_content("😀" * 2000) == "😀" * 2000
    with pytest.raises(MessageError) as empty:
        normalize_message_content("   \n\t ")
    assert empty.value.code == "MESSAGE_CONTENT_INVALID"
    assert empty.value.field == "content"
    with pytest.raises(MessageError) as too_long:
        normalize_message_content("a" * 2001)
    assert too_long.value.code == "MESSAGE_CONTENT_INVALID"


def test_subject_validation_and_email_header_sanitization() -> None:
    assert normalize_subject(None) is None
    assert normalize_subject("   ") is None
    assert normalize_subject(" 请假通知 ") == "请假通知"
    with pytest.raises(MessageError) as too_long:
        normalize_subject("b" * 201)
    assert too_long.value.code == "MESSAGE_SUBJECT_INVALID"
    assert _safe_subject("a\r\nb") == "a  b"
    assert _safe_subject(None) == "校园陪伴精灵新消息"


def test_retry_backoff_is_exponential_and_requires_three_retries() -> None:
    assert MAX_EMAIL_ATTEMPTS == 4
    assert [retry_delay_seconds(i) for i in (1, 2, 3)] == [60, 120, 240]
    with pytest.raises(ValueError):
        retry_delay_seconds(0)
    with pytest.raises(ValueError):
        retry_delay_seconds(4)


def test_fingerprint_is_stable_and_binds_payload_fields() -> None:
    from uuid import UUID

    receiver = UUID("00000000-0000-0000-0000-000000000001")
    first = message_fingerprint(
        thread_id=None, receiver_id=receiver, subject="主题", content="正文"
    )
    same = message_fingerprint(
        thread_id=None, receiver_id=receiver, subject="主题", content="正文"
    )
    other_content = message_fingerprint(
        thread_id=None, receiver_id=receiver, subject="主题", content="另一个正文"
    )
    other_subject = message_fingerprint(
        thread_id=None, receiver_id=receiver, subject="另一个主题", content="正文"
    )
    assert first == same
    assert first != other_content
    assert first != other_subject


def test_safe_delivery_error_never_leaks_smtp_response_or_email() -> None:
    class FakeSmtpError(Exception):
        pass

    exc = FakeSmtpError("550 user@example.com rejected body secret")
    text = safe_delivery_error(exc)
    assert text.endswith("FakeSmtpError")
    assert "user@example.com" not in text
    assert "secret" not in text
    assert len(text) <= 500


def test_message_outbox_cron_is_registered_every_minute() -> None:
    from app.workers.settings import WorkerSettings

    jobs = [job for job in (WorkerSettings.cron_jobs or []) if job.name == "process_message_outbox"]
    assert len(jobs) == 1
    assert jobs[0].minute is None
    assert jobs[0].second == 0