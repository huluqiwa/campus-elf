/** C 端请假 API 有状态 mock（M5-LEAVE-04，手抄后端契约，供 mock E2E 使用）。 */

import type { Page, Route } from "@playwright/test";

export interface LeaveWire {
  id: string;
  student_id: string;
  approver_id: string | null;
  student_name: string | null;
  student_no: string | null;
  class_id: string | null;
  class_name: string | null;
  reason: string | null;
  days: number | null;
  start_date: string | null;
  end_date: string | null;
  status: string;
  submitted_at: string | null;
  decided_at: string | null;
  created_at: string;
  updated_at: string;
  approval_request_id: string | null;
  approval_result: string | null;
  decision_reason: string | null;
  replayed: boolean;
}

export interface LeaveApproverWire {
  id: string;
  display_name: string | null;
  roles: string[];
}

export interface LeaveMockOptions {
  blockers?: string[];
  approvers?: LeaveApproverWire[];
  leaves?: Partial<LeaveWire>[];
  /** 列表每页条数（默认 20；测试分页时可设 1）。 */
  pageSize?: number;
  /** 首次提交在服务端生效（草稿→PENDING、记录幂等键）但响应丢失（abort），用于测试幂等重放。 */
  dropFirstSubmitResponse?: boolean;
  /** 提交固定返回业务错误信封（用于测试错误展示）。 */
  submitError?: { status: number; code: string; message: string };
}

export interface RecordedLeaveRequest {
  method: string;
  path: string;
  body: unknown;
  idempotencyKey: string | null;
}

export interface LeaveMockHandles {
  requests: RecordedLeaveRequest[];
  leaves: LeaveWire[];
}

const DEFAULT_APPROVERS: LeaveApproverWire[] = [
  { id: "teacher-1", display_name: "李老师", roles: ["HEAD_TEACHER"] },
  { id: "teacher-2", display_name: null, roles: ["COUNSELOR"] },
];

function nowIso(): string {
  return "2026-12-18T09:00:00+08:00";
}

function makeLeave(partial: Partial<LeaveWire>, seq: number): LeaveWire {
  return {
    id: partial.id ?? `leave-${seq}`,
    student_id: "student-1",
    approver_id: "teacher-1",
    student_name: "张三",
    student_no: "S2026001",
    class_id: "class-1",
    class_name: "高一(1)班",
    reason: "身体不适需要回家休息并就医复查，特此向老师请假，望批准。".repeat(2),
    days: 2,
    start_date: "2026-12-18",
    end_date: "2026-12-19",
    status: "DRAFT",
    submitted_at: null,
    decided_at: null,
    created_at: nowIso(),
    updated_at: nowIso(),
    approval_request_id: null,
    approval_result: null,
    decision_reason: null,
    replayed: false,
    ...partial,
  };
}

function json(route: Route, status: number, body: unknown): Promise<void> {
  return route.fulfill({
    status,
    contentType: "application/json",
    body: JSON.stringify(body),
  });
}

function notFound(route: Route): Promise<void> {
  return json(route, 404, { detail: { code: "LEAVE_NOT_FOUND", message: "请假单不存在" } });
}

/** mock `/api/v1/campus/leaves*` 全部端点（有状态，按 method + path 分发）。 */
export async function mockLeaveApi(
  page: Page,
  options: LeaveMockOptions = {},
): Promise<LeaveMockHandles> {
  const approvers = options.approvers ?? DEFAULT_APPROVERS;
  const pageSize = options.pageSize ?? 20;
  const handles: LeaveMockHandles = {
    requests: [],
    leaves: (options.leaves ?? []).map((item, index) => makeLeave(item, index + 1)),
  };
  let seq = handles.leaves.length;
  const submitKeys = new Map<string, string>();
  let droppedSubmit = false;

  await page.route("**/api/v1/campus/leaves**", async (route) => {
    const request = route.request();
    const method = request.method();
    const url = new URL(request.url());
    const path = url.pathname;
    const rawBody = request.postData();
    let body: unknown = null;
    if (rawBody) {
      try {
        body = JSON.parse(rawBody) as unknown;
      } catch {
        body = rawBody;
      }
    }
    handles.requests.push({
      method,
      path: path + url.search,
      body,
      idempotencyKey: request.headers()["idempotency-key"] ?? null,
    });

    if (path === "/api/v1/campus/leaves/form-context" && method === "GET") {
      return json(route, 200, {
        student_name: "张三",
        student_no: "S2026001",
        class_id: "class-1",
        class_name: "高一(1)班",
        approvers,
        blockers: options.blockers ?? [],
      });
    }

    if (path === "/api/v1/campus/leaves" && method === "GET") {
      const cursor = url.searchParams.get("cursor");
      const start = cursor ? Number(cursor.replace("cursor-", "")) || 0 : 0;
      const end = Math.min(start + pageSize, handles.leaves.length);
      return json(route, 200, {
        items: handles.leaves.slice(start, end),
        next_cursor: end < handles.leaves.length ? `cursor-${end}` : null,
      });
    }

    if (path === "/api/v1/campus/leaves" && method === "POST") {
      const payload = (body ?? {}) as Record<string, unknown>;
      seq += 1;
      const created = makeLeave(
        {
          id: `leave-${seq}`,
          approver_id: (payload.approver_id as string | null) ?? null,
          reason: (payload.reason as string | null) ?? null,
          days: (payload.days as number | null) ?? null,
          start_date: (payload.start_date as string | null) ?? null,
          end_date: (payload.end_date as string | null) ?? null,
          status: "DRAFT",
        },
        seq,
      );
      handles.leaves.unshift(created);
      return json(route, 201, created);
    }

    const submitMatch = /^\/api\/v1\/campus\/leaves\/([^/]+)\/submit$/.exec(path);
    if (submitMatch && method === "POST") {
      const leaveId = submitMatch[1];
      const target = handles.leaves.find((item) => item.id === leaveId);
      if (!target) return notFound(route);
      const key = request.headers()["idempotency-key"] ?? null;
      const replayedLeaveId = key ? submitKeys.get(key) : undefined;
      if (replayedLeaveId !== undefined) {
        if (replayedLeaveId !== leaveId) {
          return json(route, 409, {
            detail: { code: "IDEMPOTENCY_KEY_REUSED", message: "幂等键已用于其他请假单" },
          });
        }
        return json(route, 200, { ...target, replayed: true });
      }
      if (options.submitError) {
        return json(route, options.submitError.status, {
          detail: { code: options.submitError.code, message: options.submitError.message },
        });
      }
      if (target.status !== "DRAFT") {
        return json(route, 409, {
          detail: { code: "LEAVE_NOT_DRAFT", message: "仅草稿状态可提交" },
        });
      }
      target.status = "PENDING";
      target.submitted_at = nowIso();
      target.approval_request_id = "approval-1";
      if (key) submitKeys.set(key, leaveId);
      if (options.dropFirstSubmitResponse && !droppedSubmit) {
        droppedSubmit = true;
        return route.abort("failed");
      }
      return json(route, 200, target);
    }

    const withdrawMatch = /^\/api\/v1\/campus\/leaves\/([^/]+)\/withdraw$/.exec(path);
    if (withdrawMatch && method === "POST") {
      const target = handles.leaves.find((item) => item.id === withdrawMatch[1]);
      if (!target) return notFound(route);
      if (target.status !== "PENDING") {
        return json(route, 409, {
          detail: { code: "LEAVE_NOT_PENDING", message: "仅待审批状态可撤回" },
        });
      }
      target.status = "WITHDRAWN";
      return json(route, 200, target);
    }

    const detailMatch = /^\/api\/v1\/campus\/leaves\/([^/]+)$/.exec(path);
    if (detailMatch) {
      const index = handles.leaves.findIndex((item) => item.id === detailMatch[1]);
      if (index < 0) return notFound(route);
      const target = handles.leaves[index];
      if (method === "GET") return json(route, 200, target);
      if (method === "PATCH") {
        if (target.status !== "DRAFT") {
          return json(route, 409, {
            detail: { code: "LEAVE_NOT_DRAFT", message: "仅草稿状态可编辑" },
          });
        }
        const payload = (body ?? {}) as Record<string, unknown>;
        if ("approver_id" in payload) target.approver_id = payload.approver_id as string | null;
        if ("reason" in payload) target.reason = payload.reason as string | null;
        if ("days" in payload) target.days = payload.days as number | null;
        if ("start_date" in payload) target.start_date = payload.start_date as string | null;
        if ("end_date" in payload) target.end_date = payload.end_date as string | null;
        return json(route, 200, target);
      }
      if (method === "DELETE") {
        if (target.status !== "DRAFT") {
          return json(route, 409, {
            detail: { code: "LEAVE_NOT_DRAFT", message: "仅草稿状态可删除" },
          });
        }
        handles.leaves.splice(index, 1);
        return route.fulfill({ status: 204 });
      }
    }

    return json(route, 404, { detail: "未 mock 的请假接口" });
  });

  return handles;
}
