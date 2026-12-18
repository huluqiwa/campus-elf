/** C 端请假域 API（M5-LEAVE-04）：学生本人请假草稿/提交/撤回/表单上下文。
 *
 * 与后端 `app/api/campus_leaves.py` 响应模型一一对齐；所有请求走 `session.request`
 * （401 自动刷新重放），snake_case ↔ camelCase 映射集中在本文档。
 * 全部写操作仍由后端鉴权/租户/幂等/状态机兜底，本模块只透传错误。
 */

import { buildQuery, type AuthSessionRequest, type Page } from "./org";

export type LeaveStatus = "DRAFT" | "PENDING" | "APPROVED" | "REJECTED" | "WITHDRAWN";

export type LeaveApproverRole = "HEAD_TEACHER" | "COUNSELOR";

export interface LeaveApproverOption {
  id: string;
  displayName: string | null;
  roles: LeaveApproverRole[];
}

export interface LeaveFormContext {
  studentName: string | null;
  studentNo: string | null;
  classId: string | null;
  className: string | null;
  approvers: LeaveApproverOption[];
  blockers: string[];
}

export interface LeaveView {
  id: string;
  studentId: string;
  approverId: string | null;
  studentName: string | null;
  studentNo: string | null;
  classId: string | null;
  className: string | null;
  reason: string | null;
  days: number | null;
  startDate: string | null;
  endDate: string | null;
  status: string;
  submittedAt: string | null;
  decidedAt: string | null;
  createdAt: string;
  updatedAt: string;
  approvalRequestId: string | null;
  approvalResult: string | null;
  decisionReason: string | null;
  replayed: boolean;
}

export interface LeaveDraftInput {
  approverId?: string | null;
  reason?: string | null;
  days?: number | null;
  startDate?: string | null;
  endDate?: string | null;
}

export interface LeaveApi {
  getFormContext(): Promise<LeaveFormContext>;
  listLeaves(query?: { limit?: number; cursor?: string }): Promise<Page<LeaveView>>;
  getLeave(leaveId: string): Promise<LeaveView>;
  createDraft(input: LeaveDraftInput, idempotencyKey: string): Promise<LeaveView>;
  updateDraft(leaveId: string, input: LeaveDraftInput): Promise<LeaveView>;
  deleteDraft(leaveId: string): Promise<void>;
  submitLeave(leaveId: string, idempotencyKey: string): Promise<LeaveView>;
  withdrawLeave(leaveId: string): Promise<LeaveView>;
}

interface LeaveWire {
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
  replayed?: boolean;
}

interface LeaveFormContextWire {
  student_name: string | null;
  student_no: string | null;
  class_id: string | null;
  class_name: string | null;
  approvers: Array<{
    id: string;
    display_name: string | null;
    roles: LeaveApproverRole[];
  }>;
  blockers: string[];
}

function toLeaveView(wire: LeaveWire): LeaveView {
  return {
    id: wire.id,
    studentId: wire.student_id,
    approverId: wire.approver_id,
    studentName: wire.student_name,
    studentNo: wire.student_no,
    classId: wire.class_id,
    className: wire.class_name,
    reason: wire.reason,
    days: wire.days,
    startDate: wire.start_date,
    endDate: wire.end_date,
    status: wire.status,
    submittedAt: wire.submitted_at,
    decidedAt: wire.decided_at,
    createdAt: wire.created_at,
    updatedAt: wire.updated_at,
    approvalRequestId: wire.approval_request_id,
    approvalResult: wire.approval_result,
    decisionReason: wire.decision_reason,
    replayed: wire.replayed ?? false,
  };
}

function draftPayload(input: LeaveDraftInput): Record<string, unknown> {
  const payload: Record<string, unknown> = {};
  if (input.approverId !== undefined) payload.approver_id = input.approverId;
  if (input.reason !== undefined) payload.reason = input.reason;
  if (input.days !== undefined) payload.days = input.days;
  if (input.startDate !== undefined) payload.start_date = input.startDate;
  if (input.endDate !== undefined) payload.end_date = input.endDate;
  return payload;
}

function jsonInit(method: string, body: unknown, headers?: Record<string, string>): RequestInit {
  return {
    method,
    headers: { "Content-Type": "application/json", ...(headers ?? {}) },
    body: JSON.stringify(body),
  };
}

export function createLeaveApi(session: { request: AuthSessionRequest }): LeaveApi {
  return {
    async getFormContext() {
      const wire = await session.request<LeaveFormContextWire>(
        "/api/v1/campus/leaves/form-context",
      );
      return {
        studentName: wire.student_name,
        studentNo: wire.student_no,
        classId: wire.class_id,
        className: wire.class_name,
        approvers: wire.approvers.map((item) => ({
          id: item.id,
          displayName: item.display_name,
          roles: item.roles,
        })),
        blockers: wire.blockers,
      };
    },

    async listLeaves(query = {}) {
      const qs = buildQuery({ limit: query.limit, cursor: query.cursor });
      const page = await session.request<{ items: LeaveWire[]; next_cursor: string | null }>(
        `/api/v1/campus/leaves${qs}`,
      );
      return { items: page.items.map(toLeaveView), next_cursor: page.next_cursor };
    },

    async getLeave(leaveId) {
      const wire = await session.request<LeaveWire>(`/api/v1/campus/leaves/${leaveId}`);
      return toLeaveView(wire);
    },

    async createDraft(input, idempotencyKey) {
      const wire = await session.request<LeaveWire>(
        "/api/v1/campus/leaves",
        jsonInit("POST", draftPayload(input), { "Idempotency-Key": idempotencyKey }),
      );
      return toLeaveView(wire);
    },

    async updateDraft(leaveId, input) {
      const wire = await session.request<LeaveWire>(
        `/api/v1/campus/leaves/${leaveId}`,
        jsonInit("PATCH", draftPayload(input)),
      );
      return toLeaveView(wire);
    },

    async deleteDraft(leaveId) {
      await session.request<unknown>(`/api/v1/campus/leaves/${leaveId}`, { method: "DELETE" });
    },

    async submitLeave(leaveId, idempotencyKey) {
      const wire = await session.request<LeaveWire>(`/api/v1/campus/leaves/${leaveId}/submit`, {
        method: "POST",
        headers: { "Idempotency-Key": idempotencyKey },
      });
      return toLeaveView(wire);
    },

    async withdrawLeave(leaveId) {
      const wire = await session.request<LeaveWire>(`/api/v1/campus/leaves/${leaveId}/withdraw`, {
        method: "POST",
      });
      return toLeaveView(wire);
    },
  };
}
