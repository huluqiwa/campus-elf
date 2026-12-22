import { describe, expect, it } from "vitest";

import {
  campusMessageChannelLabel,
  campusMessageErrorText,
  campusMessageSenderLabel,
  campusMessageSubjectLabel,
  campusMessageSummary,
  formatCampusMessageDateTime,
  shortCampusUserId,
} from "./message-logic";

describe("campus message-logic", () => {
  it("发送方与通道标签按 系统 > 平台 > 姓名 > 短ID 回退", () => {
    expect(
      campusMessageSenderLabel({
        channel: "TENANT",
        sender_id: null,
        sender_platform_id: null,
        sender_display_name: null,
      }),
    ).toBe("系统通知");
    expect(
      campusMessageSenderLabel({
        channel: "PLATFORM",
        sender_id: null,
        sender_platform_id: "platform-1",
        sender_display_name: null,
      }),
    ).toBe("平台通知");
    expect(
      campusMessageSenderLabel({
        channel: "TENANT",
        sender_id: "u-1",
        sender_platform_id: "platform-1",
        sender_display_name: null,
      }),
    ).toBe("平台通知");
    expect(
      campusMessageSenderLabel({
        channel: "TENANT",
        sender_id: "95000000-0000-0000-0000-000000000001",
        sender_platform_id: null,
        sender_display_name: " 管理员张 ",
      }),
    ).toBe("管理员张");
    expect(
      campusMessageSenderLabel({
        channel: "TENANT",
        sender_id: "95000000-0000-0000-0000-000000000001",
        sender_platform_id: null,
        sender_display_name: " ",
      }),
    ).toBe("用户 95000000");
    expect(
      campusMessageChannelLabel({
        channel: "TENANT",
        sender_id: null,
        sender_platform_id: null,
      }),
    ).toBe("系统通知");
    expect(
      campusMessageChannelLabel({
        channel: "PLATFORM",
        sender_id: "u-1",
        sender_platform_id: null,
      }),
    ).toBe("平台通知");
    expect(
      campusMessageChannelLabel({ channel: "TENANT", sender_id: "u-1", sender_platform_id: null }),
    ).toBe("校内消息");
  });

  it("主题占位、摘要截断、短 ID 空值与时间兜底", () => {
    expect(campusMessageSubjectLabel(null)).toBe("（无主题）");
    expect(campusMessageSubjectLabel("  ")).toBe("（无主题）");
    expect(campusMessageSubjectLabel(" 通知 ")).toBe("通知");
    expect(shortCampusUserId(null)).toBe("用户 未知");
    expect(shortCampusUserId("123456789")).toBe("用户 12345678");
    expect(campusMessageSummary("   ")).toBe("（无正文）");
    expect(campusMessageSummary("  你好  ")).toBe("你好");
    expect(campusMessageSummary("字".repeat(60))).toBe("字".repeat(60));
    expect(campusMessageSummary("字".repeat(61))).toBe(`${"字".repeat(60)}…`);
    expect(formatCampusMessageDateTime(null)).toBe("—");
    expect(formatCampusMessageDateTime("not-a-date")).toBe("not-a-date");
    expect(formatCampusMessageDateTime("2026-12-22T08:00:00Z")).not.toBe("");
  });

  it("错误文案：服务端 message 优先，错误码与网络错误兜底", () => {
    expect(campusMessageErrorText({ detail: { code: "X", message: "服务端说明" } }, "兜底")).toBe(
      "服务端说明",
    );
    expect(campusMessageErrorText({ detail: { code: "MESSAGE_CURSOR_INVALID" } }, "兜底")).toBe(
      "分页游标已失效，请刷新重试",
    );
    expect(campusMessageErrorText(new Error("Failed to fetch"), "兜底")).toBe("兜底");
    expect(campusMessageErrorText(new Error("普通错误"), "兜底")).toBe("普通错误");
    expect(campusMessageErrorText({}, "兜底")).toBe("兜底");
  });
});
