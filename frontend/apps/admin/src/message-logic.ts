/** B 端消息中心纯逻辑（M5-MSG-UI）：展示标签、投递状态、草稿校验、错误归一与幂等键。 */

import { ApiError, toUserMessage, type MessageView } from "@campus-elf/api-client";

export const MESSAGE_SUBJECT_MAX = 200;
export const MESSAGE_CONTENT_MAX = 2000;
export const MESSAGE_RECIPIENT_QUERY_MAX = 50;

export const DELIVERY_STATUS_LABELS: Record<string, string> = {
  PENDING: "待发送",
  SENDING: "发送中",
  SENT: "已发送",
  RETRY: "重试中",
  DEAD: "发送失败",
};

export type DeliveryTagType = "primary" | "success" | "info" | "warning" | "danger";

export const DELIVERY_STATUS_TAG_TYPES: Record<string, DeliveryTagType> = {
  PENDING: "info",
  SENDING: "primary",
  SENT: "success",
  RETRY: "warning",
  DEAD: "danger",
};

export const MESSAGE_ERROR_FALLBACKS: Record<string, string> = {
  IDEMPOTENCY_KEY_REQUIRED: "缺少幂等键，请关闭弹窗后重试",
  IDEMPOTENCY_KEY_INVALID: "幂等键格式不正确，请关闭弹窗后重试",
  IDEMPOTENCY_KEY_REUSED: "本次发送内容已变化，请关闭弹窗后重新打开再发送",
  MESSAGE_CONTENT_INVALID: "正文需为 1–2000 个字符",
  MESSAGE_SUBJECT_INVALID: "主题不能超过 200 个字符",
  MESSAGE_RECIPIENT_NOT_FOUND: "收件人不存在或不在本校",
  MESSAGE_RECIPIENT_UNAVAILABLE: "收件人当前不可用，请重新选择",
  MESSAGE_SELF_SEND_FORBIDDEN: "不能给自己发送消息",
  MESSAGE_SENDER_UNAVAILABLE: "当前账号不可发送消息",
  MESSAGE_DELIVERY_NOT_FOUND: "投递记录不存在，请刷新后重试",
  MESSAGE_DELIVERY_NOT_DEAD: "该邮件当前不是发送失败状态，不能重发",
  MESSAGE_RECIPIENT_EMAIL_MISSING: "收件人未配置邮箱，无法重发邮件",
  MESSAGE_STUDENT_PEER_FORBIDDEN: "当前账号不能向该收件人发送消息",
  MESSAGE_NOT_FOUND: "消息不存在或已不可见",
  MESSAGE_BOX_INVALID: "消息列表参数不正确",
  MESSAGE_CURSOR_INVALID: "分页游标已失效，请刷新重试",
  MESSAGE_CANDIDATE_QUERY_INVALID: "搜索词不能超过 50 个字符",
  MESSAGE_CANDIDATE_LIMIT_INVALID: "候选数量需在 1–50 之间",
};

function trimmed(value: string | null | undefined): string {
  return (value ?? "").trim();
}

/** 发送方标签：系统通知 > 平台通知 > 同租显示名 > 用户 短ID。 */
export function messageSenderLabel(
  message: Pick<
    MessageView,
    "channel" | "sender_id" | "sender_platform_id" | "sender_display_name"
  >,
): string {
  if (message.sender_id === null && message.sender_platform_id === null) {
    return "系统通知";
  }
  if (message.channel === "PLATFORM" || message.sender_platform_id !== null) {
    return "平台通知";
  }
  const name = trimmed(message.sender_display_name);
  if (name) return name;
  return shortUserId(message.sender_id);
}

/** 发件箱「对方」标签：收件人显示名，空则「用户 短ID」。 */
export function messageCounterpartLabel(
  message: Pick<MessageView, "receiver_id" | "receiver_display_name">,
): string {
  const name = trimmed(message.receiver_display_name);
  return name || shortUserId(message.receiver_id);
}

/** 详情里的通道标签（系统/平台/校内消息）。 */
export function messageChannelLabel(
  message: Pick<MessageView, "channel" | "sender_id" | "sender_platform_id">,
): string {
  if (message.sender_id === null && message.sender_platform_id === null) {
    return "系统通知";
  }
  if (message.channel === "PLATFORM" || message.sender_platform_id !== null) {
    return "平台通知";
  }
  return "校内消息";
}

/** 空主题展示占位（不展示空字符串）。 */
export function messageSubjectLabel(subject: string | null | undefined): string {
  return trimmed(subject) || "（无主题）";
}

export function shortUserId(userId: string | null | undefined): string {
  const value = trimmed(userId);
  return `用户 ${value ? value.slice(0, 8) : "未知"}`;
}

export function deliveryStatusLabel(status: string): string {
  return DELIVERY_STATUS_LABELS[status] ?? status;
}

export function deliveryStatusTagType(status: string): DeliveryTagType {
  return DELIVERY_STATUS_TAG_TYPES[status] ?? "info";
}

export function messageReadStatusLabel(readAt: string | null): string {
  return readAt ? "已读" : "未读";
}

export function formatMessageDateTime(iso: string | null | undefined): string {
  const value = trimmed(iso);
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString("zh-CN", { hour12: false });
}

/** 与后端 Python len() 同口径：按 Unicode 码点计数。 */
export function messageTextLength(value: string): number {
  return Array.from(value).length;
}

export interface SendMessageDraftInput {
  receiverId: string | null;
  subject: string;
  content: string;
}

export type SendMessageValidation =
  | { ok: true; receiverId: string; subject: string | null; content: string }
  | {
      ok: false;
      field: "receiver_id" | "subject" | "content";
      message: string;
    };

/** 发消息草稿校验（顺序：收件人 → 主题 → 正文；后端仍是唯一门禁）。 */
export function validateSendMessageDraft(input: SendMessageDraftInput): SendMessageValidation {
  const receiverId = trimmed(input.receiverId);
  if (!receiverId) {
    return { ok: false, field: "receiver_id", message: "请选择收件人" };
  }
  const subject = trimmed(input.subject);
  if (messageTextLength(subject) > MESSAGE_SUBJECT_MAX) {
    return {
      ok: false,
      field: "subject",
      message: `主题不能超过 ${MESSAGE_SUBJECT_MAX} 个字符`,
    };
  }
  const content = trimmed(input.content);
  const contentLength = messageTextLength(content);
  if (contentLength < 1) {
    return { ok: false, field: "content", message: "请填写消息正文" };
  }
  if (contentLength > MESSAGE_CONTENT_MAX) {
    return {
      ok: false,
      field: "content",
      message: `正文不能超过 ${MESSAGE_CONTENT_MAX} 个字符`,
    };
  }
  return { ok: true, receiverId, subject: subject || null, content };
}

/** 每次打开弹窗生成一次；格式满足后端 `^[A-Za-z0-9._:-]{8,128}$`。 */
export function newMessageIdempotencyKey(): string {
  const uuid =
    typeof globalThis.crypto?.randomUUID === "function"
      ? globalThis.crypto.randomUUID()
      : `${Date.now().toString(16)}-${Math.random().toString(16).slice(2)}-${Math.random()
          .toString(16)
          .slice(2)}`;
  return `msg-${uuid}`;
}

function errorDetail(error: unknown): Record<string, unknown> | null {
  let detail: unknown;
  if (error instanceof ApiError) {
    detail = error.detail;
  } else if (typeof error === "object" && error !== null && "detail" in error) {
    detail = (error as { detail?: unknown }).detail;
  } else {
    return null;
  }
  return typeof detail === "object" && detail !== null ? (detail as Record<string, unknown>) : null;
}

/** 服务端 message 优先；缺失时按错误码映射兜底；再兜底通用文案。 */
export function messageErrorText(error: unknown, fallback: string): string {
  const detail = errorDetail(error);
  if (detail) {
    const message = detail.message;
    if (typeof message === "string" && message.trim()) return message.trim();
    const code = detail.code;
    if (typeof code === "string" && MESSAGE_ERROR_FALLBACKS[code]) {
      return MESSAGE_ERROR_FALLBACKS[code];
    }
  }
  return toUserMessage(error, fallback);
}
