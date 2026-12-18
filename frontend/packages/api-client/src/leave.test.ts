/** leave API 单元测试：路径/方法/幂等头/snake_case ↔ camelCase 映射/错误传播。 */

import { describe, expect, it, vi } from "vitest";

import { createLeaveApi } from "./leave";
import type { AuthSessionRequest } from "./org";

const LEAVE_WIRE = {
  id: "leave-1",
  student_id: "stu-1",
  approver_id: "t-1",
  student_name: "张三",
  student_no: "S2026001",
  class_id: "class-1",
  class_name: "高一(1)班",
  reason: "身体不适需要回家休息并就医复查，望老师批准。".repeat(3),
  days: 2,
  start_date: "2026-12-18",
  end_date: "2026-12-19",
  status: "DRAFT",
  submitted_at: null,
  decided_at: null,
  created_at: "2026-12-18T08:00:00+08:00",
  updated_at: "2026-12-18T08:00:00+08:00",
  approval_request_id: null,
  approval_result: null,
  decision_reason: null,
  replayed: false,
};

function makeApi() {
  const request = vi.fn(async <T>(path: string, init?: RequestInit): Promise<T> => {
    void path;
    void init;
    return { ...LEAVE_WIRE } as unknown as T;
  });
  const api = createLeaveApi({ request: request as unknown as AuthSessionRequest });
  return { api, request };
}

describe("createLeaveApi", () => {
  it("getFormContext：路径 + 字段映射（含审批人角色与阻塞码）", async () => {
    const { api, request } = makeApi();
    request.mockResolvedValueOnce({
      student_name: "张三",
      student_no: "S2026001",
      class_id: "class-1",
      class_name: "高一(1)班",
      approvers: [{ id: "t-1", display_name: "李老师", roles: ["HEAD_TEACHER", "COUNSELOR"] }],
      blockers: [],
    });
    const context = await api.getFormContext();
    expect(request.mock.calls[0][0]).toBe("/api/v1/campus/leaves/form-context");
    expect(context).toEqual({
      studentName: "张三",
      studentNo: "S2026001",
      classId: "class-1",
      className: "高一(1)班",
      approvers: [{ id: "t-1", displayName: "李老师", roles: ["HEAD_TEACHER", "COUNSELOR"] }],
      blockers: [],
    });
  });

  it("listLeaves：查询参数 + 分页映射", async () => {
    const { api, request } = makeApi();
    request.mockResolvedValueOnce({ items: [LEAVE_WIRE], next_cursor: "c-2" });
    const page = await api.listLeaves({ limit: 20, cursor: "c-1" });
    expect(request.mock.calls[0][0]).toBe("/api/v1/campus/leaves?limit=20&cursor=c-1");
    expect(page.next_cursor).toBe("c-2");
    expect(page.items[0]).toMatchObject({
      id: "leave-1",
      studentId: "stu-1",
      approverId: "t-1",
      startDate: "2026-12-18",
      endDate: "2026-12-19",
      replayed: false,
    });
  });

  it("listLeaves：无参数时不带问号", async () => {
    const { api, request } = makeApi();
    request.mockResolvedValueOnce({ items: [], next_cursor: null });
    await api.listLeaves();
    expect(request.mock.calls[0][0]).toBe("/api/v1/campus/leaves");
  });

  it("getLeave：详情路径 + 映射 replayed 透传", async () => {
    const { api, request } = makeApi();
    request.mockResolvedValueOnce({ ...LEAVE_WIRE, replayed: true });
    const leave = await api.getLeave("leave-1");
    expect(request.mock.calls[0][0]).toBe("/api/v1/campus/leaves/leave-1");
    expect(leave.replayed).toBe(true);
    expect(leave.decisionReason).toBeNull();
  });

  it("createDraft：POST + Idempotency-Key + 仅传已提供字段（snake_case）", async () => {
    const { api, request } = makeApi();
    await api.createDraft(
      {
        approverId: "t-1",
        reason: " 缘由 ",
        startDate: "2026-12-18",
        endDate: "2026-12-19",
        days: 2,
      },
      "leave-key-0001",
    );
    const [path, init] = request.mock.calls[0];
    expect(path).toBe("/api/v1/campus/leaves");
    expect(init?.method).toBe("POST");
    expect((init?.headers as Record<string, string>)["Idempotency-Key"]).toBe("leave-key-0001");
    expect(JSON.parse(String(init?.body))).toEqual({
      approver_id: "t-1",
      reason: " 缘由 ",
      start_date: "2026-12-18",
      end_date: "2026-12-19",
      days: 2,
    });
  });

  it("updateDraft：PATCH 只发送传入字段（支持显式置空 null）", async () => {
    const { api, request } = makeApi();
    await api.updateDraft("leave-1", { approverId: null, reason: "新缘由" });
    const [path, init] = request.mock.calls[0];
    expect(path).toBe("/api/v1/campus/leaves/leave-1");
    expect(init?.method).toBe("PATCH");
    expect(JSON.parse(String(init?.body))).toEqual({ approver_id: null, reason: "新缘由" });
  });

  it("deleteDraft：DELETE 无 body", async () => {
    const { api, request } = makeApi();
    request.mockResolvedValueOnce(undefined);
    await api.deleteDraft("leave-1");
    expect(request.mock.calls[0][0]).toBe("/api/v1/campus/leaves/leave-1");
    expect(request.mock.calls[0][1]?.method).toBe("DELETE");
  });

  it("submitLeave：POST + Idempotency-Key + 无 body", async () => {
    const { api, request } = makeApi();
    await api.submitLeave("leave-1", "submit-key-0001");
    const [path, init] = request.mock.calls[0];
    expect(path).toBe("/api/v1/campus/leaves/leave-1/submit");
    expect(init?.method).toBe("POST");
    expect((init?.headers as Record<string, string>)["Idempotency-Key"]).toBe("submit-key-0001");
    expect(init?.body).toBeUndefined();
  });

  it("withdrawLeave：POST 无 body 无幂等头 + 映射状态", async () => {
    const { api, request } = makeApi();
    request.mockResolvedValueOnce({ ...LEAVE_WIRE, status: "WITHDRAWN" });
    const leave = await api.withdrawLeave("leave-1");
    const [path, init] = request.mock.calls[0];
    expect(path).toBe("/api/v1/campus/leaves/leave-1/withdraw");
    expect(init?.method).toBe("POST");
    expect(init?.headers).toBeUndefined();
    expect(leave.status).toBe("WITHDRAWN");
  });

  it("错误由 session.request 抛出并向上传播", async () => {
    const { api, request } = makeApi();
    const error = new Error("请假缘由不少于 50 字");
    request.mockRejectedValueOnce(error);
    await expect(api.submitLeave("leave-1", "submit-key-0001")).rejects.toBe(error);
  });
});
