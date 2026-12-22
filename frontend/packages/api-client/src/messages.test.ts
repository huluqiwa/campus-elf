import { describe, expect, it, vi } from "vitest";

import { createMessagesApi } from "./messages";
import type { MessageView } from "./messages";

function sessionStub(
  handler: (path: string, init?: RequestInit) => { body?: unknown } | undefined,
): {
  session: { request: <T>(path: string, init?: RequestInit) => Promise<T> };
  calls: { path: string; init?: RequestInit }[];
} {
  const calls: { path: string; init?: RequestInit }[] = [];
  const request = vi.fn(async <T>(path: string, init?: RequestInit): Promise<T> => {
    calls.push({ path, init });
    return (handler(path, init)?.body ?? {}) as T;
  });
  return {
    session: { request: request as <T>(path: string, init?: RequestInit) => Promise<T> },
    calls,
  };
}

const MESSAGE: MessageView = {
  id: "m-1",
  thread_id: "t-1",
  channel: "TENANT",
  subject: "校务通知",
  sender_id: "u-1",
  sender_platform_id: null,
  sender_display_name: "管理员张",
  receiver_id: "u-2",
  receiver_display_name: "李老师",
  content: "正文",
  read_at: null,
  template_code: null,
  created_at: "2026-12-22T08:00:00Z",
  delivery: {
    id: "d-1",
    channel: "EMAIL",
    status: "PENDING",
    attempts: 0,
    next_retry_at: null,
    last_error: null,
    sent_at: null,
  },
  replayed: false,
};

describe("createMessagesApi", () => {
  it("listSchoolMessages 带 box/limit/cursor 查询串（空值省略）", async () => {
    const { session, calls } = sessionStub(() => ({
      body: { messages: [MESSAGE], next_cursor: null },
    }));
    const api = createMessagesApi(session);

    const page = await api.listSchoolMessages({ box: "sent", limit: 20, cursor: "cur 1" });
    await api.listSchoolMessages();
    await api.listSchoolMessages({ box: "inbox", limit: 20, cursor: null });

    expect(calls[0].path).toBe("/api/v1/school/messages?box=sent&limit=20&cursor=cur+1");
    expect(calls[1].path).toBe("/api/v1/school/messages?box=inbox");
    expect(calls[2].path).toBe("/api/v1/school/messages?box=inbox&limit=20");
    expect(page.messages[0]?.sender_display_name).toBe("管理员张");
    expect(page.next_cursor).toBeNull();
  });

  it("sendSchoolMessage 发 POST + Idempotency-Key + snake_case 载荷；主题缺省不发送", async () => {
    const { session, calls } = sessionStub(() => ({ body: MESSAGE }));
    const api = createMessagesApi(session);

    const sent = await api.sendSchoolMessage(
      { receiverId: "u-2", content: "正文", subject: " 校务通知 " },
      "msg-0001",
    );
    await api.sendSchoolMessage({ receiverId: "u-2", content: "无主题" }, "msg-0002");

    expect(calls[0].path).toBe("/api/v1/school/messages");
    expect(calls[0].init?.method).toBe("POST");
    expect((calls[0].init?.headers as Record<string, string>)["Idempotency-Key"]).toBe("msg-0001");
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({
      receiver_id: "u-2",
      content: "正文",
      subject: " 校务通知 ",
    });
    expect(JSON.parse(String(calls[1].init?.body))).toEqual({
      receiver_id: "u-2",
      content: "无主题",
    });
    expect((calls[1].init?.headers as Record<string, string>)["Idempotency-Key"]).toBe("msg-0002");
    expect(sent.id).toBe("m-1");
  });

  it("markSchoolMessageRead / resendSchoolMessageDelivery 走 POST；重发响应解包 delivery", async () => {
    const { session, calls } = sessionStub((path) =>
      path.endsWith("/resend")
        ? {
            body: {
              delivery: { ...MESSAGE.delivery, status: "PENDING", attempts: 0, id: "d-1" },
            },
          }
        : { body: { ...MESSAGE, read_at: "2026-12-22T09:00:00Z" } },
    );
    const api = createMessagesApi(session);

    const read = await api.markSchoolMessageRead("m-1");
    const delivery = await api.resendSchoolMessageDelivery("m-1", "d-1");

    expect(calls[0].path).toBe("/api/v1/school/messages/m-1/read");
    expect(calls[0].init?.method).toBe("POST");
    expect(calls[0].init?.body).toBeUndefined();
    expect(read.read_at).toBe("2026-12-22T09:00:00Z");
    expect(calls[1].path).toBe("/api/v1/school/messages/m-1/deliveries/d-1/resend");
    expect(calls[1].init?.method).toBe("POST");
    // 后端响应形状为 {delivery: {...}}，API 封装必须解包后再返回投递对象。
    expect(delivery).toEqual({
      id: "d-1",
      channel: "EMAIL",
      status: "PENDING",
      attempts: 0,
      next_retry_at: null,
      last_error: null,
      sent_at: null,
    });
    expect(delivery.id).toBe("d-1");
    expect(delivery.status).toBe("PENDING");
  });

  it("listMessageRecipientCandidates 编码 q/limit；listCampusMessages 编码 limit/cursor", async () => {
    const { session, calls } = sessionStub((path) =>
      path.includes("recipient-candidates")
        ? { body: { items: [{ id: "u-2", display_name: "李老师" }], has_more: true } }
        : { body: { messages: [MESSAGE], next_cursor: "next-1" } },
    );
    const api = createMessagesApi(session);

    const candidates = await api.listMessageRecipientCandidates({ q: "李 老师", limit: 10 });
    await api.listMessageRecipientCandidates();
    const campus = await api.listCampusMessages({ limit: 20, cursor: "c-1" });
    await api.listCampusMessages();

    expect(calls[0].path).toBe(
      "/api/v1/school/messages/recipient-candidates?q=%E6%9D%8E+%E8%80%81%E5%B8%88&limit=10",
    );
    expect(calls[1].path).toBe("/api/v1/school/messages/recipient-candidates");
    expect(candidates.items[0]?.display_name).toBe("李老师");
    expect(candidates.has_more).toBe(true);
    expect(calls[2].path).toBe("/api/v1/campus/messages?limit=20&cursor=c-1");
    expect(calls[3].path).toBe("/api/v1/campus/messages");
    expect(campus.messages[0]?.id).toBe("m-1");
    expect(campus.next_cursor).toBe("next-1");
  });

  it("空字段与空投递保持 null 原样透传", async () => {
    const { session } = sessionStub(() => ({
      body: {
        messages: [
          {
            ...MESSAGE,
            channel: "PLATFORM",
            sender_id: null,
            sender_platform_id: "p-1",
            sender_display_name: null,
            receiver_display_name: null,
            subject: null,
            delivery: null,
          },
        ],
        next_cursor: null,
      },
    }));
    const api = createMessagesApi(session);
    const page = await api.listCampusMessages();

    expect(page.messages[0]?.sender_display_name).toBeNull();
    expect(page.messages[0]?.receiver_display_name).toBeNull();
    expect(page.messages[0]?.delivery).toBeNull();
    expect(page.messages[0]?.subject).toBeNull();
  });
});
