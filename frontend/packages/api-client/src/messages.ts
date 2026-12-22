/** 消息中心域 API（M5-MSG-UI）：B 端收件箱/发件箱/发送/已读/死信重发/收件人候选 + C 端只读收件箱。
 *
 * 与后端 `app/api/school_messages.py` / `campus_messages.py` 响应模型一一对齐；
 * 所有错误（403 权限、404 跨租、409 状态冲突、422 校验）由后端裁决并以 `{code, message}` 返回，
 * 本模块只透传，页面根据服务端 message 与错误码兜底展示。
 */

import { buildQuery, type AuthSessionRequest } from "./org";

export interface MessageDeliveryView {
  id: string;
  channel: string;
  status: string;
  attempts: number;
  next_retry_at: string | null;
  last_error: string | null;
  sent_at: string | null;
}

export interface MessageView {
  id: string;
  thread_id: string;
  channel: "TENANT" | "PLATFORM" | string;
  subject: string | null;
  sender_id: string | null;
  sender_platform_id: string | null;
  sender_display_name: string | null;
  receiver_id: string;
  receiver_display_name: string | null;
  content: string;
  read_at: string | null;
  template_code: string | null;
  created_at: string;
  delivery: MessageDeliveryView | null;
  replayed?: boolean;
}

export interface MessageListResponse {
  messages: MessageView[];
  next_cursor: string | null;
}

export interface MessageRecipientCandidateView {
  id: string;
  display_name: string | null;
}

export interface MessageRecipientCandidateList {
  items: MessageRecipientCandidateView[];
  has_more: boolean;
}

export interface SendSchoolMessageInput {
  receiverId: string;
  content: string;
  subject?: string | null;
}

export interface SchoolMessageListQuery {
  box?: "inbox" | "sent";
  limit?: number;
  cursor?: string | null;
}

export interface MessageListQuery {
  limit?: number;
  cursor?: string | null;
}

export interface MessageRecipientCandidatesQuery {
  q?: string | null;
  limit?: number;
}

export interface MessagesApi {
  /** B 端收件箱/发件箱（游标分页）。 */
  listSchoolMessages(query?: SchoolMessageListQuery): Promise<MessageListResponse>;
  /** B 端发送 1:1 纯文本消息（必填幂等键；同键同载荷重放）。 */
  sendSchoolMessage(input: SendSchoolMessageInput, idempotencyKey: string): Promise<MessageView>;
  /** B 端收件人标记已读（幂等）。 */
  markSchoolMessageRead(messageId: string): Promise<MessageView>;
  /** 发送者重发 DEAD 邮件投递。 */
  resendSchoolMessageDelivery(messageId: string, deliveryId: string): Promise<MessageDeliveryView>;
  /** B 端发消息收件人远程搜索（只返回 id + 显示名）。 */
  listMessageRecipientCandidates(
    query?: MessageRecipientCandidatesQuery,
  ): Promise<MessageRecipientCandidateList>;
  /** C 端只读收件箱（无投递状态、无已读接口）。 */
  listCampusMessages(query?: MessageListQuery): Promise<MessageListResponse>;
}

function jsonInit(method: string, body: unknown, headers?: Record<string, string>): RequestInit {
  return {
    method,
    headers: { "Content-Type": "application/json", ...(headers ?? {}) },
    body: JSON.stringify(body),
  };
}

export function createMessagesApi(session: { request: AuthSessionRequest }): MessagesApi {
  const request = session.request;

  return {
    async listSchoolMessages(query = {}) {
      const qs = buildQuery({
        box: query.box ?? "inbox",
        limit: query.limit,
        cursor: query.cursor,
      });
      return request<MessageListResponse>(`/api/v1/school/messages${qs}`);
    },

    async sendSchoolMessage(input, idempotencyKey) {
      const payload: Record<string, unknown> = {
        receiver_id: input.receiverId,
        content: input.content,
      };
      if (input.subject !== undefined) payload.subject = input.subject;
      return request<MessageView>(
        "/api/v1/school/messages",
        jsonInit("POST", payload, { "Idempotency-Key": idempotencyKey }),
      );
    },

    async markSchoolMessageRead(messageId) {
      return request<MessageView>(`/api/v1/school/messages/${messageId}/read`, {
        method: "POST",
      });
    },

    async resendSchoolMessageDelivery(messageId, deliveryId) {
      const response = await request<{ delivery: MessageDeliveryView }>(
        `/api/v1/school/messages/${messageId}/deliveries/${deliveryId}/resend`,
        { method: "POST" },
      );
      return response.delivery;
    },

    async listMessageRecipientCandidates(query = {}) {
      const qs = buildQuery({ q: query.q, limit: query.limit });
      return request<MessageRecipientCandidateList>(
        `/api/v1/school/messages/recipient-candidates${qs}`,
      );
    },

    async listCampusMessages(query = {}) {
      const qs = buildQuery({ limit: query.limit, cursor: query.cursor });
      return request<MessageListResponse>(`/api/v1/campus/messages${qs}`);
    },
  };
}
