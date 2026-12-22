import { describe, expect, it, vi } from "vitest";

import { createAccountTerminationApi } from "./account-termination";
import type { MyTerminationView, TerminationDetailView } from "./account-termination";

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

const MY: MyTerminationView = {
  id: "term-1",
  status: "PENDING_APPROVAL",
  initiator_type: "SELF",
  retention_start_at: null,
  retention_end_at: null,
  freeze_started_at: null,
  appeal_submitted_at: null,
  created_at: "2026-12-22T08:00:00Z",
  reject_reason: null,
  events: [{ event_type: "submitted", created_at: "2026-12-22T08:00:00Z" }],
};

const DETAIL: TerminationDetailView = {
  id: "term-1",
  status: "RETENTION_READONLY",
  initiator_type: "ADMIN",
  subject_user_id: "u-2",
  subject_display_name: "李同学",
  subject_user_type: "student",
  requested_by: "u-1",
  requested_by_display_name: "王老师",
  retention_end_at: "2026-12-27T08:00:00Z",
  created_at: "2026-12-22T08:00:00Z",
  reason: "违规撤权",
  approval_request_id: "apv-1",
  retention_start_at: "2026-12-22T09:00:00Z",
  freeze_started_at: null,
  freeze_reason: null,
  appeal_submitted_at: null,
  updated_at: "2026-12-22T09:00:00Z",
  events: [
    {
      event_type: "submitted",
      created_at: "2026-12-22T08:00:00Z",
      actor_id: "u-1",
      actor_display_name: "王老师",
      reason: "违规撤权",
    },
  ],
  proof_generated_at: null,
  proof_backup_expiry_at: null,
};

const SUBMIT_VIEW = {
  id: "term-1",
  status: "PENDING_APPROVAL",
  initiator_type: "SELF",
  subject_user_id: "u-1",
  requested_by: "u-1",
  approval_request_id: "apv-1",
  retention_start_at: null,
  retention_end_at: null,
  created_at: "2026-12-22T08:00:00Z",
  replayed: false,
};

describe("createAccountTerminationApi", () => {
  it("C 端进度与 B 端列表编码 limit/cursor/status/initiator_type，空值省略", async () => {
    const { session, calls } = sessionStub((path) =>
      path.includes("/campus/")
        ? { body: { items: [MY], next_cursor: null } }
        : { body: { items: [], next_cursor: "next-1" } },
    );
    const api = createAccountTerminationApi(session);

    const mine = await api.getMyAccountTermination({ limit: 20, cursor: "cur 1" });
    await api.getMyAccountTermination();
    await api.listSchoolAccountTerminations({
      status: "FROZEN",
      initiator_type: "ADMIN",
      limit: 20,
      cursor: "c-1",
    });
    await api.listSchoolAccountTerminations({ limit: 20, status: null, initiator_type: undefined });

    expect(calls[0].path).toBe("/api/v1/campus/account-termination/me?limit=20&cursor=cur+1");
    expect(calls[1].path).toBe("/api/v1/campus/account-termination/me");
    expect(calls[2].path).toBe(
      "/api/v1/school/account-terminations?status=FROZEN&initiator_type=ADMIN&limit=20&cursor=c-1",
    );
    expect(calls[3].path).toBe("/api/v1/school/account-terminations?limit=20");
    expect(mine.items[0]?.id).toBe("term-1");
    expect(mine.next_cursor).toBeNull();
  });

  it("详情与管理员候选走 GET，候选编码 q/limit", async () => {
    const { session, calls } = sessionStub((path) =>
      path.includes("subject-candidates")
        ? {
            body: {
              items: [{ id: "u-2", display_name: "李 同学", user_type: "student" }],
              has_more: true,
            },
          }
        : { body: DETAIL },
    );
    const api = createAccountTerminationApi(session);

    const detail = await api.getSchoolAccountTermination("term-1");
    const candidates = await api.listTerminationSubjectCandidates({ q: "李 同学", limit: 10 });
    await api.listTerminationSubjectCandidates();

    expect(calls[0].path).toBe("/api/v1/school/account-terminations/term-1");
    expect(calls[0].init?.method).toBeUndefined();
    expect(detail.freeze_reason).toBeNull();
    expect(detail.events[0]?.actor_display_name).toBe("王老师");
    expect(calls[1].path).toBe(
      "/api/v1/school/account-terminations/subject-candidates?q=%E6%9D%8E+%E5%90%8C%E5%AD%A6&limit=10",
    );
    expect(calls[2].path).toBe("/api/v1/school/account-terminations/subject-candidates");
    expect(candidates.items[0]?.display_name).toBe("李 同学");
    expect(candidates.has_more).toBe(true);
  });

  it("写方法带 Idempotency-Key 与 snake_case 载荷（自助提交缺省理由不发送）", async () => {
    const { session, calls } = sessionStub(() => ({ body: SUBMIT_VIEW }));
    const api = createAccountTerminationApi(session);

    const self = await api.submitSelfAccountTermination({ reason: "个人原因" }, "term-0001");
    await api.submitSelfAccountTermination({}, "term-0002");
    await api.submitSelfAccountTermination({ reason: null }, "term-0003");

    expect(calls[0].path).toBe("/api/v1/campus/account-termination");
    expect(calls[0].init?.method).toBe("POST");
    expect((calls[0].init?.headers as Record<string, string>)["Idempotency-Key"]).toBe("term-0001");
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({ reason: "个人原因" });
    expect(JSON.parse(String(calls[1].init?.body))).toEqual({});
    expect(JSON.parse(String(calls[2].init?.body))).toEqual({ reason: null });
    expect(self.id).toBe("term-1");

    await api.submitSelfAccountTerminationAppeal({ reason: "情况有误" }, "term-0004");
    expect(calls[3].path).toBe("/api/v1/campus/account-termination/appeal");
    expect((calls[3].init?.headers as Record<string, string>)["Idempotency-Key"]).toBe("term-0004");
    expect(JSON.parse(String(calls[3].init?.body))).toEqual({ reason: "情况有误" });

    await api.submitAdminAccountTermination(
      { subjectUserId: "u-2", reason: "违规撤权" },
      "term-0005",
    );
    expect(calls[4].path).toBe("/api/v1/school/account-terminations");
    expect((calls[4].init?.headers as Record<string, string>)["Idempotency-Key"]).toBe("term-0005");
    expect(JSON.parse(String(calls[4].init?.body))).toEqual({
      subject_user_id: "u-2",
      reason: "违规撤权",
    });
  });

  it("冻结/解冻/申诉复核路径、幂等键与 extend_days 映射", async () => {
    const { session, calls } = sessionStub(() => ({ body: SUBMIT_VIEW }));
    const api = createAccountTerminationApi(session);

    await api.freezeSchoolAccountTermination("term-1", { reason: "人工复核" }, "term-1001");
    await api.unfreezeSchoolAccountTermination(
      "term-1",
      { reason: "复核完毕", extendDays: 3 },
      "term-1002",
    );
    await api.reviewSchoolAccountTerminationAppeal(
      "term-1",
      { decision: "revoke", reason: "误裁" },
      "term-1003",
    );

    expect(calls.map((call) => call.path)).toEqual([
      "/api/v1/school/account-terminations/term-1/freeze",
      "/api/v1/school/account-terminations/term-1/unfreeze",
      "/api/v1/school/account-terminations/term-1/appeal-review",
    ]);
    expect((calls[0].init?.headers as Record<string, string>)["Idempotency-Key"]).toBe("term-1001");
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({ reason: "人工复核" });
    expect((calls[1].init?.headers as Record<string, string>)["Idempotency-Key"]).toBe("term-1002");
    expect(JSON.parse(String(calls[1].init?.body))).toEqual({
      reason: "复核完毕",
      extend_days: 3,
    });
    expect((calls[2].init?.headers as Record<string, string>)["Idempotency-Key"]).toBe("term-1003");
    expect(JSON.parse(String(calls[2].init?.body))).toEqual({
      decision: "revoke",
      reason: "误裁",
    });
  });
});
