/** C 端消息中心纯逻辑（M5-MSG-UI）：发送方标签、通道标签、摘要与错误文案。 */

import type { MessageView } from "@campus-elf/api-client";

function trimmed(value: string | null | undefined): string {
  return (value ?? "").trim();
}

export function campusMessageSenderLabel(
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
  return shortCampusUserId(message.sender_id);
}

export function campusMessageChannelLabel(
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

export function shortCampusUserId(userId: string | null | undefined): string {
  const value = trimmed(userId);
  return `用户 ${value ? value.slice(0, 8) : "未知"}`;
}

export function campusMessageSubjectLabel(subject: string | null | undefined): string {
  return trimmed(subject) || "（无主题）";
}

/** 列表摘要：去首尾空白，超过 60 个码点截断加省略号。 */
export function campusMessageSummary(content: string | null | undefined): string {
  const value = trimmed(content);
  if (!value) return "（无正文）";
  const chars = Array.from(value);
  return chars.length > 60 ? `${chars.slice(0, 60).join("")}…` : value;
}

export function formatCampusMessageDateTime(iso: string | null | undefined): string {
  const value = trimmed(iso);
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString("zh-CN", { hour12: false });
}

/** 后端 `{code, message}` 优先，退回通用文案；不显示英文网络异常。 */
export function campusMessageErrorText(error: unknown, fallback: string): string {
  let detail: unknown;
  if (typeof error === "object" && error !== null && "detail" in error) {
    detail = (error as { detail?: unknown }).detail;
  }
  if (typeof detail === "object" && detail !== null) {
    const message = (detail as { message?: unknown }).message;
    if (typeof message === "string" && message.trim()) return message.trim();
    const code = (detail as { code?: unknown }).code;
    if (code === "MESSAGE_CURSOR_INVALID") return "分页游标已失效，请刷新重试";
    if (code === "MESSAGE_NOT_FOUND") return "消息不存在或已不可见";
  }
  if (error instanceof Error && error.message) {
    const technical = /failed to fetch|networkerror|load failed|aborted/i.test(error.message);
    if (!technical) return error.message;
  }
  return fallback;
}
