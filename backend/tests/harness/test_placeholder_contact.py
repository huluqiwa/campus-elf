"""TD-538：示例/占位联系方式纯函数单测（无外部依赖）。"""

import pytest

from app.harness.placeholder_contact import (
    PLACEHOLDER_CONTACT_REPLACEMENT,
    sanitize_placeholder_contacts,
)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "紧急情况可以拨打校心理援助热线（示例号码：0000-0000000）[1]。",
            f"紧急情况可以拨打校心理援助热线（{PLACEHOLDER_CONTACT_REPLACEMENT}）[1]。",
        ),
        (
            "- 紧急情况可拨打校心理援助热线（示例：0000-0000000）。",
            f"- 紧急情况可拨打校心理援助热线（{PLACEHOLDER_CONTACT_REPLACEMENT}）。",
        ),
        (
            "可拨打热线(示例号码: 0000-0000000)。",
            f"可拨打热线（{PLACEHOLDER_CONTACT_REPLACEMENT}）。",
        ),
        (
            "可拨打热线示例：0000-0000000。",
            f"可拨打热线{PLACEHOLDER_CONTACT_REPLACEMENT}。",
        ),
        (
            "测试电话：００００－０００００００。",
            f"{PLACEHOLDER_CONTACT_REPLACEMENT}。",
        ),
        (
            "占位号码：0000 0000 0000。",
            f"{PLACEHOLDER_CONTACT_REPLACEMENT}。",
        ),
        (
            "请拨打（0000-0000000）咨询。",
            f"请拨打（{PLACEHOLDER_CONTACT_REPLACEMENT}）咨询。",
        ),
        (
            "示例号码为 000-0000-0000。",
            f"{PLACEHOLDER_CONTACT_REPLACEMENT}。",
        ),
        (
            "测试热线：12345。",
            f"{PLACEHOLDER_CONTACT_REPLACEMENT}。",
        ),
    ],
)
def test_sanitizes_placeholder_phone_numbers(source: str, expected: str) -> None:
    result = sanitize_placeholder_contacts(source)
    assert result.text == expected
    assert result.redactions == 1


@pytest.mark.parametrize(
    "text",
    [
        "紧急情况可拨打 110、120 或 12356。",
        "校心理援助热线：0754-88888888。",
        "服务热线 400-800-1234，工作时间 08:00-23:30。",
        "手机号 13800138000，日期 2026-12-17，金额 1000 元。",
        "示例：请在工作日到心理中心前台办理。",
        "示例日期：2026-12-17 与学年 2026-2027。",
        "示例：2026-12-17，示例：2026-2027。",
        "测试：预算 10000 元。",
        "馆内温度保持 25 度左右，可借 3 本图书。",
        "编号 20240001 与房间 204。",
        "全零日期 0000-00-00，超长编号 0000000000000000。",
    ],
)
def test_does_not_touch_real_numbers_or_plain_text(text: str) -> None:
    result = sanitize_placeholder_contacts(text)
    assert result.text == text
    assert result.redactions == 0


def test_multiple_placeholders_and_idempotence() -> None:
    source = "示例号码：0000-0000000；备用（0000 0000）。"
    first = sanitize_placeholder_contacts(source)
    assert first.redactions == 2
    assert "0000" not in first.text
    assert first.text.count(PLACEHOLDER_CONTACT_REPLACEMENT) == 2

    second = sanitize_placeholder_contacts(first.text)
    assert second.text == first.text
    assert second.redactions == 0


def test_preserves_citation_markers_and_speech_punctuation() -> None:
    source = "紧急情况可拨打校心理援助热线（示例：0000-0000000）[2]。"
    result = sanitize_placeholder_contacts(source)
    assert result.text.endswith("）[2]。")
    assert "[2]" in result.text