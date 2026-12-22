import type { Page, Route } from "@playwright/test";

import { DEFAULT_ACTOR_USER_ID } from "./rbac-mock";

/**
 * 消息中心接口 mock（M5-MSG-UI）：有状态的 B 端收件箱/发件箱、已读、发送、收件人候选、
 * 死信重发与 C 端只读收件箱。
 *
 * 契约对齐 `app/api/school_messages.py` / `campus_messages.py` 与 `message_schemas.py`：
 * - B 端列表 `GET /api/v1/school/messages?box=inbox|sent&limit=&cursor=` 返回 `{messages, next_cursor}`；
 * - 发送 POST 必填 `Idempotency-Key`（缺省 422 IDEMPOTENCY_KEY_REQUIRED），成功 201；
 * - 已读 POST `/{id}/read` 返回更新后的消息（幂等；失败不改状态）；
 * - 重发 POST `/{id}/deliveries/{delivery_id}/resend` 返回更新后的投递记录（DEAD→PENDING）；
 * - 候选 GET `/recipient-candidates?q=&limit=` 返回 `{items, has_more}`，仅 id + display_name；
 * - C 端 GET `/api/v1/campus/messages?limit=&cursor=` 只读列表。
 * 判据手抄后端（TD-253 口径），全栈收口由后续真实栈 E2E/集成测试承担。
 */

export const SELF = DEFAULT_ACTOR_USER_ID;

export interface MessageDeliveryFixture {
  id: string;
  channel: string;
  status: string;
  attempts: number;
  next_retry_at: string | null;
  last_error: string | null;
  sent_at: string | null;
}

export interface MessageFixture {
  id: string;
  thread_id: string;
  channel: "TENANT" | "PLATFORM";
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
  delivery: MessageDeliveryFixture | null;
  replayed?: boolean;
}

export interface MessageCandidateFixture {
  id: string;
  display_name: string | null;
}

export interface MessageApiFailure {
  status: number;
  code: string;
  message: string;
}

export interface FailurePlan extends MessageApiFailure {
  /** 连续失败次数（默认 1；用完后按成功处理）。 */
  times?: number;
}

export interface MessageMockCaptures {
  listUrls: string[];
  markReadCalls: string[];
  sendCalls: { body: Record<string, unknown>; idempotencyKey: string | null }[];
  recipientSearchCalls: string[];
  resendCalls: { messageId: string; deliveryId: string }[];
  campusListCalls: string[];
}

export interface MessageMockOptions {
  inbox?: MessageFixture[];
  sent?: MessageFixture[];
  campus?: MessageFixture[];
  candidates?: MessageCandidateFixture[];
  /** B 端每页条数（默认 20；测试分页时可设 2 等）。 */
  bPageSize?: number;
  /** C 端每页条数（默认 20）。 */
  campusPageSize?: number;
  /** 第 N 次（1 基）收件箱列表请求返回 500，用于验证「数据可能不是最新」横幅。 */
  inboxFailRequests?: number[];
  sentFailRequests?: number[];
  /** 第 N 次（1 基）C 端列表请求返回 500，用于验证首屏错误与加载更多重试。 */
  campusFailRequests?: number[];
  /** 已读失败计划（默认失败 1 次；之后成功）。 */
  markReadFailure?: FailurePlan;
  /** 发送失败计划（默认失败 1 次；之后成功）。 */
  sendFailure?: FailurePlan;
  /** 重发失败计划（默认失败 1 次；之后成功）。 */
  resendFailure?: FailurePlan;
  /** 收件人候选搜索失败计划（默认失败 1 次；之后成功）。 */
  candidatesFailure?: FailurePlan;
}

export interface MessageMock {
  captures: MessageMockCaptures;
  state: {
    inbox: MessageFixture[];
    sent: MessageFixture[];
    campus: MessageFixture[];
  };
}

function delivery(overrides: Partial<MessageDeliveryFixture> = {}): MessageDeliveryFixture {
  return {
    id: "delivery-1",
    channel: "EMAIL",
    status: "PENDING",
    attempts: 0,
    next_retry_at: null,
    last_error: null,
    sent_at: null,
    ...overrides,
  };
}

export function messageFixture(overrides: Partial<MessageFixture> = {}): MessageFixture {
  return {
    id: "msg-inbox-1",
    thread_id: "thread-1",
    channel: "TENANT",
    subject: "校务通知",
    sender_id: "95000000-0000-0000-0000-000000000001",
    sender_platform_id: null,
    sender_display_name: "管理员张",
    receiver_id: SELF,
    receiver_display_name: "我",
    content: "请查看本周校务安排，按时参加教研活动。",
    read_at: null,
    template_code: null,
    created_at: "2026-12-22T08:00:00Z",
    delivery: null,
    replayed: false,
    ...overrides,
  };
}

export const FIXTURE_INBOX_MESSAGES: MessageFixture[] = [
  messageFixture({
    id: "inbox-unread",
    sender_id: "95000000-0000-0000-0000-000000000011",
    sender_display_name: "李老师",
    subject: "校务通知",
    content: "请查看本周校务安排，按时参加教研活动。",
    read_at: null,
    created_at: "2026-12-22T08:00:00Z",
  }),
  messageFixture({
    id: "inbox-system",
    channel: "TENANT",
    subject: "审批待办",
    sender_id: null,
    sender_platform_id: null,
    sender_display_name: null,
    content: "您有新的审批待办，请及时处理。",
    template_code: "APPROVAL_TODO",
    read_at: "2026-12-21T10:00:00Z",
    created_at: "2026-12-21T09:00:00Z",
  }),
  messageFixture({
    id: "inbox-platform",
    channel: "PLATFORM",
    subject: null,
    sender_id: null,
    sender_platform_id: "platform-1",
    sender_display_name: null,
    content: "平台维护通知正文，请提前保存工作内容。",
    read_at: "2026-12-20T10:00:00Z",
    created_at: "2026-12-20T08:30:00Z",
  }),
  messageFixture({
    id: "inbox-fallback",
    sender_id: "95000000-0000-0000-0000-000000000009",
    sender_display_name: "   ",
    subject: "",
    content: "空姓名与空主题样例正文。",
    read_at: null,
    created_at: "2026-12-19T08:00:00Z",
  }),
];

export const FIXTURE_SENT_MESSAGES: MessageFixture[] = [
  messageFixture({
    id: "sent-pending",
    thread_id: "thread-sent-1",
    subject: "已发送样例",
    sender_id: SELF,
    sender_display_name: "我",
    receiver_id: "95000000-0000-0000-0000-000000000011",
    receiver_display_name: "李老师",
    content: "已发送消息正文。",
    created_at: "2026-12-22T07:30:00Z",
    delivery: delivery({ id: "delivery-pending", status: "PENDING" }),
  }),
  messageFixture({
    id: "sent-dead",
    thread_id: "thread-sent-2",
    subject: "发送失败样例",
    sender_id: SELF,
    sender_display_name: "我",
    receiver_id: "95000000-0000-0000-0000-000000000012",
    receiver_display_name: "王老师",
    content: "邮件投递失败消息正文。",
    created_at: "2026-12-21T07:30:00Z",
    delivery: delivery({
      id: "delivery-dead",
      status: "DEAD",
      attempts: 4,
      last_error: "smtp timeout",
    }),
  }),
];

export const FIXTURE_CAMPUS_MESSAGES: MessageFixture[] = [
  messageFixture({
    id: "campus-1",
    sender_id: "95000000-0000-0000-0000-000000000001",
    sender_display_name: "管理员张",
    receiver_id: SELF,
    receiver_display_name: "我",
    subject: "校内通知",
    content: "请查看校内通知正文，按时到校。",
    created_at: "2026-12-22T08:00:00Z",
  }),
  messageFixture({
    id: "campus-system",
    subject: "审批进度",
    sender_id: null,
    sender_platform_id: null,
    sender_display_name: null,
    content: "您的申请已有新的处理进度，请查看。",
    template_code: "APPROVAL_APPROVED",
    created_at: "2026-12-21T08:00:00Z",
  }),
  messageFixture({
    id: "campus-platform",
    channel: "PLATFORM",
    subject: "平台通知",
    sender_id: null,
    sender_platform_id: "platform-1",
    sender_display_name: null,
    content: "平台维护通知正文。",
    created_at: "2026-12-20T08:00:00Z",
  }),
];

export const FIXTURE_CANDIDATES: MessageCandidateFixture[] = [
  { id: "user-2", display_name: "李老师" },
  { id: "user-3", display_name: "王老师" },
  { id: "user-4", display_name: null },
];

function json(route: Route, status: number, body: unknown): Promise<void> {
  return route.fulfill({
    status,
    contentType: "application/json",
    body: JSON.stringify(body),
  });
}

function errorBody(failure: MessageApiFailure): { detail: { code: string; message: string } } {
  return { detail: { code: failure.code, message: failure.message } };
}

function consumeFailure(plan: FailurePlan | null | undefined): FailurePlan | null {
  if (!plan) return null;
  const remaining = plan.times ?? 1;
  if (remaining <= 0) return null;
  plan.times = remaining - 1;
  return plan;
}

function parseOffset(cursor: string | null): number {
  if (!cursor) return 0;
  const value = Number(cursor);
  return Number.isFinite(value) && value >= 0 ? Math.floor(value) : 0;
}

function paginate<T>(
  items: T[],
  cursor: string | null,
  pageSize: number,
): { page: T[]; nextCursor: string | null } {
  const start = parseOffset(cursor);
  const page = items.slice(start, start + pageSize);
  const end = start + page.length;
  return { page, nextCursor: end < items.length ? String(end) : null };
}

export async function mockMessagesApi(
  page: Page,
  options: MessageMockOptions = {},
): Promise<MessageMock> {
  const state = {
    inbox: (options.inbox ?? FIXTURE_INBOX_MESSAGES).map((item) => ({ ...item })),
    sent: (options.sent ?? FIXTURE_SENT_MESSAGES).map((item) => ({
      ...item,
      delivery: item.delivery ? { ...item.delivery } : null,
    })),
    campus: (options.campus ?? FIXTURE_CAMPUS_MESSAGES).map((item) => ({ ...item })),
  };
  const candidates = (options.candidates ?? FIXTURE_CANDIDATES).map((item) => ({ ...item }));
  const captures: MessageMockCaptures = {
    listUrls: [],
    markReadCalls: [],
    sendCalls: [],
    recipientSearchCalls: [],
    resendCalls: [],
    campusListCalls: [],
  };

  let inboxRequests = 0;
  let sentRequests = 0;
  let campusRequests = 0;
  let sentSequence = 0;
  const inboxFails = new Set(options.inboxFailRequests ?? []);
  const sentFails = new Set(options.sentFailRequests ?? []);
  const campusFails = new Set(options.campusFailRequests ?? []);
  let markReadFailure = options.markReadFailure
    ? { ...options.markReadFailure, times: options.markReadFailure.times ?? 1 }
    : null;
  let sendFailure = options.sendFailure
    ? { ...options.sendFailure, times: options.sendFailure.times ?? 1 }
    : null;
  let resendFailure = options.resendFailure
    ? { ...options.resendFailure, times: options.resendFailure.times ?? 1 }
    : null;
  let candidatesFailure = options.candidatesFailure
    ? { ...options.candidatesFailure, times: options.candidatesFailure.times ?? 1 }
    : null;

  const bPageSize = options.bPageSize ?? 20;
  const campusPageSize = options.campusPageSize ?? 20;

  await page.route("**/api/v1/school/messages**", async (route) => {
    const request = route.request();
    const method = request.method();
    const url = new URL(request.url());
    const pathname = url.pathname;

    if (method === "GET" && pathname.endsWith("/recipient-candidates")) {
      captures.recipientSearchCalls.push(`${pathname}${url.search}`);
      const failed = consumeFailure(candidatesFailure);
      if (failed) {
        candidatesFailure = { ...failed, times: failed.times ?? 0 };
        return json(route, failed.status, errorBody(failed));
      }
      const q = (url.searchParams.get("q") ?? "").trim().toLowerCase();
      const limit = Number(url.searchParams.get("limit") ?? "20") || 20;
      const matched = candidates.filter((item) => {
        if (!q) return true;
        return (item.display_name ?? "").toLowerCase().includes(q);
      });
      return json(route, 200, {
        items: matched.slice(0, limit),
        has_more: matched.length > limit,
      });
    }

    if (
      method === "POST" &&
      /\/api\/v1\/school\/messages\/[^/]+\/deliveries\/[^/]+\/resend$/.test(pathname)
    ) {
      const match = /\/messages\/([^/]+)\/deliveries\/([^/]+)\/resend$/.exec(pathname);
      const messageId = decodeURIComponent(match?.[1] ?? "");
      const deliveryId = decodeURIComponent(match?.[2] ?? "");
      captures.resendCalls.push({ messageId, deliveryId });
      const failed = consumeFailure(resendFailure);
      if (failed) {
        resendFailure = { ...failed, times: failed.times ?? 0 };
        return json(route, failed.status, errorBody(failed));
      }
      const message = state.sent.find((item) => item.id === messageId);
      if (!message || !message.delivery || message.delivery.id !== deliveryId) {
        return json(
          route,
          404,
          errorBody({ status: 404, code: "MESSAGE_DELIVERY_NOT_FOUND", message: "投递记录不存在" }),
        );
      }
      if (message.delivery.status !== "DEAD") {
        return json(
          route,
          409,
          errorBody({
            status: 409,
            code: "MESSAGE_DELIVERY_NOT_DEAD",
            message: "该邮件当前不是发送失败状态，不能重发",
          }),
        );
      }
      message.delivery = {
        ...message.delivery,
        status: "PENDING",
        attempts: 0,
        next_retry_at: null,
        last_error: null,
        sent_at: null,
      };
      // 与后端 ResendResponse 契约一致：{delivery: {...}}。
      return json(route, 200, { delivery: message.delivery });
    }

    if (method === "POST" && /\/api\/v1\/school\/messages\/[^/]+\/read$/.test(pathname)) {
      const match = /\/messages\/([^/]+)\/read$/.exec(pathname);
      const messageId = decodeURIComponent(match?.[1] ?? "");
      captures.markReadCalls.push(messageId);
      const failed = consumeFailure(markReadFailure);
      if (failed) {
        if (markReadFailure) markReadFailure = { ...failed, times: failed.times ?? 0 };
        return json(route, failed.status, errorBody(failed));
      }
      const all = [...state.inbox, ...state.sent, ...state.campus];
      const message = all.find((item) => item.id === messageId);
      if (!message) {
        return json(
          route,
          404,
          errorBody({ status: 404, code: "MESSAGE_NOT_FOUND", message: "消息不存在或已不可见" }),
        );
      }
      message.read_at = message.read_at ?? "2026-12-22T10:00:00Z";
      return json(route, 200, message);
    }

    if (method === "POST" && pathname.endsWith("/api/v1/school/messages")) {
      const body = (request.postDataJSON() ?? {}) as Record<string, unknown>;
      const idempotencyKey = request.headers()["idempotency-key"] ?? null;
      captures.sendCalls.push({ body, idempotencyKey });
      if (!idempotencyKey) {
        return json(
          route,
          422,
          errorBody({
            status: 422,
            code: "IDEMPOTENCY_KEY_REQUIRED",
            message: "缺少 Idempotency-Key",
          }),
        );
      }
      const failed = consumeFailure(sendFailure);
      if (failed) {
        sendFailure = { ...failed, times: failed.times ?? 0 };
        return json(route, failed.status, errorBody(failed));
      }
      sentSequence += 1;
      const receiverId = String(body.receiver_id ?? "");
      const candidate = candidates.find((item) => item.id === receiverId);
      const created = messageFixture({
        id: `sent-new-${sentSequence}`,
        thread_id: `thread-new-${sentSequence}`,
        subject: typeof body.subject === "string" ? body.subject : null,
        sender_id: SELF,
        sender_display_name: "我",
        receiver_id: receiverId,
        receiver_display_name: candidate?.display_name ?? null,
        content: String(body.content ?? ""),
        created_at: "2026-12-22T11:00:00Z",
        delivery: delivery({ id: `delivery-new-${sentSequence}`, status: "PENDING" }),
      });
      state.sent.unshift(created);
      return json(route, 201, created);
    }

    if (method === "GET" && pathname.endsWith("/api/v1/school/messages")) {
      const box = url.searchParams.get("box") === "sent" ? "sent" : "inbox";
      const cursor = url.searchParams.get("cursor");
      captures.listUrls.push(`${pathname}${url.search}`);
      if (box === "inbox") {
        inboxRequests += 1;
        if (inboxFails.has(inboxRequests)) {
          return json(route, 500, { detail: "收件箱加载失败" });
        }
        const { page: items, nextCursor } = paginate(state.inbox, cursor, bPageSize);
        return json(route, 200, { messages: items, next_cursor: nextCursor });
      }
      sentRequests += 1;
      if (sentFails.has(sentRequests)) {
        return json(route, 500, { detail: "发件箱加载失败" });
      }
      const { page: items, nextCursor } = paginate(state.sent, cursor, bPageSize);
      return json(route, 200, { messages: items, next_cursor: nextCursor });
    }

    return json(route, 404, { detail: "未匹配的消息接口" });
  });

  await page.route("**/api/v1/campus/messages**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const pathname = url.pathname;
    if (request.method() === "GET" && pathname.endsWith("/api/v1/campus/messages")) {
      campusRequests += 1;
      captures.campusListCalls.push(`${pathname}${url.search}`);
      if (campusFails.has(campusRequests)) {
        return json(route, 500, { detail: "消息加载失败" });
      }
      const cursor = url.searchParams.get("cursor");
      const { page: items, nextCursor } = paginate(state.campus, cursor, campusPageSize);
      return json(route, 200, { messages: items, next_cursor: nextCursor });
    }
    if (request.method() === "POST" && pathname.endsWith("/api/v1/campus/messages")) {
      return json(route, 404, { detail: "C 端消息发送本轮未开放页面入口" });
    }
    return json(route, 404, { detail: "未匹配的 C 端消息接口" });
  });

  return { captures, state };
}
