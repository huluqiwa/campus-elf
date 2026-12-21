import { describe, expect, it, vi } from "vitest";

import { createApprovalsApi } from "./approvals";
import { ApiError } from "./auth";
import type { ApprovalDetailView, ApprovalRequestView } from "./approvals";

function sessionStub(
  handler: (path: string, init?: RequestInit) => { status?: number; body?: unknown } | undefined,
): {
  session: { request: <T>(path: string, init?: RequestInit) => Promise<T> };
  calls: { path: string; init?: RequestInit }[];
} {
  const calls: { path: string; init?: RequestInit }[] = [];
  const request = vi.fn(async <T>(path: string, init?: RequestInit): Promise<T> => {
    calls.push({ path, init });
    const scripted = handler(path, init);
    if (scripted?.status !== undefined && scripted.status >= 400) {
      throw new ApiError("失败", scripted.status, scripted.body);
    }
    return (scripted?.body ?? {}) as T;
  });
  return {
    session: { request: request as <T>(path: string, init?: RequestInit) => Promise<T> },
    calls,
  };
}

const REQUEST: ApprovalRequestView = {
  id: "r-1",
  type_code: "KB_DOCUMENT",
  title: "知识库文档审批：课程大纲",
  status: "PENDING",
  result: null,
  reject_reason: null,
  submitter_id: "u-1",
  document_version_id: "v-1",
  leave_request_id: null,
  account_termination_request_id: null,
  payload: { version_id: "v-1", document_title: "课程大纲" },
  current_step: 1,
  created_at: "2026-11-07T00:00:00Z",
  completed_at: null,
};

const DETAIL: ApprovalDetailView = {
  request: REQUEST,
  steps: [
    {
      id: "s-1",
      step_no: 1,
      status: "PENDING",
      approver_id: null,
      acted_by: null,
      acted_at: null,
      comment: null,
      reminded_at: null,
      escalated_at: null,
    },
  ],
  actions: [
    {
      id: "a-1",
      actor_id: "u-1",
      action: "submit",
      reason: null,
      created_at: "2026-11-07T00:00:00Z",
    },
  ],
  cc_recipients: [],
  can_edit_cc: false,
};

describe("createApprovalsApi", () => {
  it("listTodo/listDone/listCc 带 cursor、limit、type_code、status 查询串（空值省略）", async () => {
    const { session, calls } = sessionStub(() => ({
      body: { items: [REQUEST], next_cursor: null },
    }));
    const api = createApprovalsApi(session);

    await api.listTodo({ limit: 20, cursor: "cur-1" });
    await api.listTodo({ limit: 20, type_code: "LEAVE", status: null });
    await api.listDone({ limit: 20, type_code: "KB_DOCUMENT", status: "APPROVED" });
    await api.listCc({ limit: 20, cursor: "cur 2", type_code: "LEAVE", status: "REJECTED" });

    expect(calls[0].path).toBe("/api/v1/school/approvals/todo?limit=20&cursor=cur-1");
    expect(calls[1].path).toBe("/api/v1/school/approvals/todo?limit=20&type_code=LEAVE");
    expect(calls[2].path).toBe(
      "/api/v1/school/approvals/done?limit=20&type_code=KB_DOCUMENT&status=APPROVED",
    );
    expect(calls[3].path).toBe(
      "/api/v1/school/approvals/cc?limit=20&cursor=cur+2&type_code=LEAVE&status=REJECTED",
    );
  });

  it("replaceCc 发 PUT {user_ids}；listCcCandidates 编码 q/limit", async () => {
    const { session, calls } = sessionStub((path) => {
      if (path.endsWith("/cc")) {
        return {
          body: {
            request_id: "r-1",
            recipients: [
              {
                id: "cc-1",
                user_id: "u-2",
                added_by: "u-1",
                created_at: "2026-11-07T00:00:00Z",
                display_name: "李老师",
              },
            ],
          },
        };
      }
      return { body: { items: [{ id: "u-2", display_name: "李老师" }], has_more: true } };
    });
    const api = createApprovalsApi(session);

    const replaced = await api.replaceCc("r-1", ["u-2", "u-3"]);
    await api.listCcCandidates("r-1", { q: "李 老师", limit: 10 });
    await api.listCcCandidates("r-1");

    expect(calls[0].path).toBe("/api/v1/school/approvals/r-1/cc");
    expect(calls[0].init?.method).toBe("PUT");
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({ user_ids: ["u-2", "u-3"] });
    expect(replaced.recipients[0]?.display_name).toBe("李老师");
    expect(calls[1].path).toBe(
      "/api/v1/school/approvals/r-1/cc-candidates?q=%E6%9D%8E+%E8%80%81%E5%B8%88&limit=10",
    );
    expect(calls[2].path).toBe("/api/v1/school/approvals/r-1/cc-candidates");
  });

  it("审批类型超时配置 GET/PUT 打到 approval-types", async () => {
    const config = {
      code: "LEAVE",
      name: "请假审批",
      enabled: true,
      remind_after_hours: 30,
      escalate_after_hours: 60,
    };
    const { session, calls } = sessionStub((path) =>
      path.endsWith("/approval-types") ? { body: [config] } : { body: config },
    );
    const api = createApprovalsApi(session);

    const list = await api.listApprovalTypeConfigs();
    const updated = await api.updateApprovalTypeConfig("LEAVE", {
      remind_after_hours: 30,
      escalate_after_hours: 60,
      reason: "调整阈值",
    });

    expect(calls[0].path).toBe("/api/v1/school/approval-types");
    expect(calls[1].path).toBe("/api/v1/school/approval-types/LEAVE");
    expect(calls[1].init?.method).toBe("PUT");
    expect(JSON.parse(String(calls[1].init?.body))).toEqual({
      remind_after_hours: 30,
      escalate_after_hours: 60,
      reason: "调整阈值",
    });
    expect(list[0]?.code).toBe("LEAVE");
    expect(updated.remind_after_hours).toBe(30);
  });

  it("getDetail 按请求 id 取详情", async () => {
    const { session, calls } = sessionStub(() => ({ body: DETAIL }));
    const detail = await createApprovalsApi(session).getDetail("r-1");

    expect(calls[0].path).toBe("/api/v1/school/approvals/r-1");
    expect(detail.request.id).toBe("r-1");
    expect(detail.actions[0]?.action).toBe("submit");
  });

  it("approve 默认发空对象请求体；reject 原样透传理由", async () => {
    const { session, calls } = sessionStub(() => ({ body: { ...REQUEST, status: "APPROVED" } }));
    const api = createApprovalsApi(session);

    await api.approve("r-1");
    await api.reject("r-1", { reason: " 内容不符 " });

    expect(calls[0].path).toBe("/api/v1/school/approvals/r-1/approve");
    expect(calls[0].init?.method).toBe("POST");
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({});
    expect(calls[1].path).toBe("/api/v1/school/approvals/r-1/reject");
    expect(JSON.parse(String(calls[1].init?.body))).toEqual({ reason: " 内容不符 " });
  });

  it("cancel 不带请求体", async () => {
    const { session, calls } = sessionStub(() => ({
      body: { ...REQUEST, status: "CANCELLED", result: "cancel" },
    }));
    const result = await createApprovalsApi(session).cancel("r-1");

    expect(calls[0].path).toBe("/api/v1/school/approvals/r-1/cancel");
    expect(calls[0].init?.method).toBe("POST");
    expect(calls[0].init?.body).toBeUndefined();
    expect(result.status).toBe("CANCELLED");
  });

  it("submitKbVersion/createKbBuild 打到 KB 侧两个门禁端点", async () => {
    const { session, calls } = sessionStub(() => ({
      body: {
        request_id: "r-2",
        document_version_id: "v-2",
        title: "t",
        status: "PENDING",
        submitter_id: "u-1",
        created_at: "2026-11-07T00:00:00Z",
      },
    }));
    const api = createApprovalsApi(session);

    await api.submitKbVersion("v-2");
    await api.createKbBuild("v-2");

    expect(calls[0].path).toBe("/api/v1/school/kb/document-versions/v-2/submit-approval");
    expect(calls[0].init?.method).toBe("POST");
    expect(calls[1].path).toBe("/api/v1/school/kb/document-versions/v-2/build");
  });

  it("422/403/409 错误原样透传 detail（供调用方取 code/message）", async () => {
    const { session } = sessionStub((path) => {
      if (path.endsWith("/reject")) {
        return {
          status: 422,
          body: { code: "REJECT_REASON_REQUIRED", message: "驳回必须填写理由" },
        };
      }
      return {
        status: 403,
        body: {
          code: "SELF_APPROVAL_FORBIDDEN",
          message: "提交人或上传者不能审批该文档版本（无例外通道）",
        },
      };
    });
    const api = createApprovalsApi(session);

    const rejectError = await api.reject("r-1", { reason: "" }).then(
      () => null,
      (error: unknown) => error,
    );
    expect(rejectError).toBeInstanceOf(ApiError);
    expect((rejectError as ApiError).status).toBe(422);
    expect((rejectError as ApiError).detail).toEqual({
      code: "REJECT_REASON_REQUIRED",
      message: "驳回必须填写理由",
    });

    const approveError = await api.approve("r-1").then(
      () => null,
      (error: unknown) => error,
    );
    expect((approveError as ApiError).status).toBe(403);
    expect((approveError as ApiError).detail).toEqual({
      code: "SELF_APPROVAL_FORBIDDEN",
      message: "提交人或上传者不能审批该文档版本（无例外通道）",
    });
  });
});
