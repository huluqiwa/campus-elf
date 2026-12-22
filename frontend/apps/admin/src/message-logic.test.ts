import { ApiError } from "@campus-elf/api-client";
import { describe, expect, it } from "vitest";

import {
  deliveryStatusLabel,
  deliveryStatusTagType,
  formatMessageDateTime,
  messageChannelLabel,
  messageCounterpartLabel,
  messageErrorText,
  messageReadStatusLabel,
  messageSenderLabel,
  messageSubjectLabel,
  newMessageIdempotencyKey,
  shortUserId,
  validateSendMessageDraft,
} from "./message-logic";

describe("message-logic 展示规则", () => {
  it("发送方标签按 系统 > 平台 > 姓名 > 短ID 顺序回退", () => {
    expect(
      messageSenderLabel({
        channel: "TENANT",
        sender_id: null,
        sender_platform_id: null,
        sender_display_name: null,
      }),
    ).toBe("系统通知");
    expect(
      messageSenderLabel({
        channel: "PLATFORM",
        sender_id: null,
        sender_platform_id: "p-123456789",
        sender_display_name: "平台运营",
      }),
    ).toBe("平台通知");
    expect(
      messageSenderLabel({
        channel: "TENANT",
        sender_id: "u-1",
        sender_platform_id: "p-1",
        sender_display_name: null,
      }),
    ).toBe("平台通知");
    expect(
      messageSenderLabel({
        channel: "TENANT",
        sender_id: "95000000-0000-0000-0000-000000000001",
        sender_platform_id: null,
        sender_display_name: "  李老师  ",
      }),
    ).toBe("李老师");
    expect(
      messageSenderLabel({
        channel: "TENANT",
        sender_id: "95000000-0000-0000-0000-000000000001",
        sender_platform_id: null,
        sender_display_name: "   ",
      }),
    ).toBe("用户 95000000");
  });

  it("发件箱对方标签、通道标签、主题占位与短 ID 空值防护", () => {
    expect(
      messageCounterpartLabel({
        receiver_id: "abcdefgh-1234",
        receiver_display_name: " 王老师 ",
      }),
    ).toBe("王老师");
    expect(
      messageCounterpartLabel({ receiver_id: "abcdefgh-1234", receiver_display_name: null }),
    ).toBe("用户 abcdefgh");
    expect(
      messageChannelLabel({
        channel: "TENANT",
        sender_id: null,
        sender_platform_id: null,
      }),
    ).toBe("系统通知");
    expect(
      messageChannelLabel({
        channel: "PLATFORM",
        sender_id: "u-1",
        sender_platform_id: null,
      }),
    ).toBe("平台通知");
    expect(
      messageChannelLabel({
        channel: "TENANT",
        sender_id: "u-1",
        sender_platform_id: null,
      }),
    ).toBe("校内消息");
    expect(messageSubjectLabel(null)).toBe("（无主题）");
    expect(messageSubjectLabel("   ")).toBe("（无主题）");
    expect(messageSubjectLabel(" 通知 ")).toBe("通知");
    expect(shortUserId(null)).toBe("用户 未知");
    expect(shortUserId("")).toBe("用户 未知");
    expect(shortUserId("123456789")).toBe("用户 12345678");
    expect(messageReadStatusLabel(null)).toBe("未读");
    expect(messageReadStatusLabel("2026-12-22T00:00:00Z")).toBe("已读");
  });

  it("投递状态映射未知值保持原样", () => {
    expect(deliveryStatusLabel("PENDING")).toBe("待发送");
    expect(deliveryStatusLabel("SENDING")).toBe("发送中");
    expect(deliveryStatusLabel("SENT")).toBe("已发送");
    expect(deliveryStatusLabel("RETRY")).toBe("重试中");
    expect(deliveryStatusLabel("DEAD")).toBe("发送失败");
    expect(deliveryStatusLabel("OTHER")).toBe("OTHER");
    expect(deliveryStatusTagType("DEAD")).toBe("danger");
    expect(deliveryStatusTagType("OTHER")).toBe("info");
  });

  it("时间格式：空值/非法原样兜底，合法转本地字符串", () => {
    expect(formatMessageDateTime(null)).toBe("—");
    expect(formatMessageDateTime("")).toBe("—");
    expect(formatMessageDateTime("not-a-date")).toBe("not-a-date");
    expect(formatMessageDateTime("2026-12-22T08:00:00Z")).not.toBe("");
  });
});

describe("message-logic 草稿校验与幂等键", () => {
  it("收件人必选、主题去空白后≤200、正文去空白后 1–2000（按码点）", () => {
    expect(validateSendMessageDraft({ receiverId: null, subject: "", content: "正文" })).toEqual({
      ok: false,
      field: "receiver_id",
      message: "请选择收件人",
    });
    expect(validateSendMessageDraft({ receiverId: "  ", subject: "", content: "正文" })).toEqual({
      ok: false,
      field: "receiver_id",
      message: "请选择收件人",
    });

    const subject200 = "主".repeat(200);
    expect(
      validateSendMessageDraft({ receiverId: "u-2", subject: subject200, content: "正文" }),
    ).toEqual({ ok: true, receiverId: "u-2", subject: subject200, content: "正文" });
    expect(
      validateSendMessageDraft({
        receiverId: "u-2",
        subject: "主".repeat(201),
        content: "正文",
      }),
    ).toEqual({ ok: false, field: "subject", message: "主题不能超过 200 个字符" });

    expect(validateSendMessageDraft({ receiverId: "u-2", subject: "   ", content: "   " })).toEqual(
      { ok: false, field: "content", message: "请填写消息正文" },
    );
    expect(
      validateSendMessageDraft({
        receiverId: "u-2",
        subject: "",
        content: "😀".repeat(2001),
      }),
    ).toEqual({ ok: false, field: "content", message: "正文不能超过 2000 个字符" });

    expect(
      validateSendMessageDraft({
        receiverId: " u-2 ",
        subject: "  通知  ",
        content: "  你好  ",
      }),
    ).toEqual({ ok: true, receiverId: "u-2", subject: "通知", content: "你好" });
    expect(
      validateSendMessageDraft({ receiverId: "u-2", subject: "   ", content: "你好" }),
    ).toEqual({ ok: true, receiverId: "u-2", subject: null, content: "你好" });
  });

  it("幂等键每次生成 msg- 前缀且满足后端字符/长度要求", () => {
    const first = newMessageIdempotencyKey();
    const second = newMessageIdempotencyKey();
    expect(first).toMatch(/^msg-[A-Za-z0-9._:-]{8,128}$/);
    expect(second).toMatch(/^msg-[A-Za-z0-9._:-]{8,128}$/);
    expect(first).not.toBe(second);
  });
});

describe("message-logic 错误文案", () => {
  it("服务端 message 优先；无 message 时按 code 兜底；再兜底通用文案", () => {
    expect(
      messageErrorText(
        new ApiError("失败", 422, { code: "MESSAGE_CONTENT_INVALID", message: "正文不能为空" }),
        "兜底",
      ),
    ).toBe("正文不能为空");
    expect(
      messageErrorText(new ApiError("失败", 422, { code: "MESSAGE_CONTENT_INVALID" }), "兜底"),
    ).toBe("正文需为 1–2000 个字符");
    expect(
      messageErrorText(new ApiError("失败", 409, { code: "MESSAGE_DELIVERY_NOT_DEAD" }), "兜底"),
    ).toBe("该邮件当前不是发送失败状态，不能重发");
    expect(
      messageErrorText(
        new ApiError("失败", 422, { code: "MESSAGE_CANDIDATE_QUERY_INVALID" }),
        "兜底",
      ),
    ).toBe("搜索词不能超过 50 个字符");
    expect(
      messageErrorText(
        new ApiError("失败", 422, { code: "MESSAGE_CANDIDATE_LIMIT_INVALID" }),
        "兜底",
      ),
    ).toBe("候选数量需在 1–50 之间");
    expect(messageErrorText(new Error("Failed to fetch"), "兜底")).toBe("兜底");
    expect(messageErrorText(new ApiError("失败", 500, ["bad"]), "兜底")).toBe("失败");
  });
});
