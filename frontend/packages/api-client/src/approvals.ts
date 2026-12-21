/** 审批中心域 API（M3 KB-02B）。
 *
 * 与后端 `app/api/school_approvals.py` 响应模型一一对齐；KB 侧两个入口
 * （`submit-approval` / `build`）挂在本文档域而不是 kb.ts——它们消费的是审批契约的
 * 错误码（`APPROVAL_ALREADY_PENDING` 等），与 kb.ts 的读契约分开放，调用方一眼分清。
 * 错误（403 自批/越权、404 跨租、409 重复、422 理由）由调用方从异常 detail 里取
 * `{code, message}` 展示；后端是唯一门禁，本模块只透传。
 */

import { buildQuery, type AuthSessionRequest, type Page } from "./org";

/** 审批单（对齐 `ApprovalRequestResponse`；`payload` 是提交时的版本快照，结构由提交方决定）。 */
export interface ApprovalRequestView {
  id: string;
  type_code: string;
  title: string;
  /** `PENDING` / `APPROVED` / `REJECTED` / `CANCELLED`（`approval/service.py` 的 `_REQUEST_STATUS_SQL`）。 */
  status: string;
  /** 最终动作：`approve` / `reject` / `cancel`；PENDING 时为 null。 */
  result: string | null;
  reject_reason: string | null;
  submitter_id: string;
  /** 仅 KB_DOCUMENT 类型非空（引擎层可空列是为非 KB 类型预留）。 */
  document_version_id: string | null;
  leave_request_id: string | null;
  account_termination_request_id: string | null;
  payload: Record<string, unknown> | null;
  current_step: number;
  created_at: string;
  completed_at: string | null;
}

/** 审批步骤（本点恒 1 步；对齐 `ApprovalStepResponse`）。 */
export interface ApprovalStepView {
  id: string;
  step_no: number;
  status: string;
  approver_id: string | null;
  acted_by: string | null;
  acted_at: string | null;
  comment: string | null;
  reminded_at: string | null;
  escalated_at: string | null;
}

/** 审批动作留痕（对齐 `ApprovalActionResponse`；`action ∈ submit/approve/reject/cancel`）。 */
export interface ApprovalActionView {
  id: string;
  actor_id: string;
  action: string;
  reason: string | null;
  created_at: string;
}

/** 审批抄送人（对齐 `ApprovalCcRecipientResponse`；`display_name` 可空，前端回退短 ID）。 */
export interface ApprovalCcRecipientView {
  id: string;
  user_id: string;
  added_by: string;
  created_at: string;
  display_name: string | null;
}

/** 抄送候选（对齐 `ApprovalCcCandidateResponse`；只含 id + 显示名）。 */
export interface ApprovalCcCandidateView {
  id: string;
  display_name: string | null;
}

export interface ApprovalCcCandidateList {
  items: ApprovalCcCandidateView[];
  has_more: boolean;
}

export interface ApprovalCcReplaceResult {
  request_id: string;
  recipients: ApprovalCcRecipientView[];
}

/** 审批单详情（对齐 `ApprovalDetailResponse`）。 */
export interface ApprovalDetailView {
  request: ApprovalRequestView;
  steps: ApprovalStepView[];
  actions: ApprovalActionView[];
  cc_recipients: ApprovalCcRecipientView[];
  can_edit_cc: boolean;
}

/** 待办/已办/抄送列表查询：`type_code` 可选；`status` 仅已办/抄送可传终态。 */
export interface ApprovalListQuery {
  limit?: number;
  cursor?: string;
  type_code?: string | null;
  status?: string | null;
}

export interface ApprovalCcCandidatesQuery {
  q?: string | null;
  limit?: number;
}

/** 审批类型超时配置（对齐 `ApprovalTypeConfigResponse`）。 */
export interface ApprovalTypeConfigView {
  code: string;
  name: string;
  enabled: boolean;
  remind_after_hours: number;
  escalate_after_hours: number;
}

/** 更新审批类型超时配置（对齐 `ApprovalTypeConfigUpdatePayload`）。 */
export interface ApprovalTypeConfigUpdateInput {
  remind_after_hours: number;
  escalate_after_hours: number;
  reason: string;
}

/** 通过/驳回请求体：驳回理由必填由后端裁决（422），通过可不填。 */
export interface ApprovalDecideInput {
  reason?: string | null;
}

/** KB 版本提交审批结果（对齐 `KbApprovalSubmitResponse`）。 */
export interface KbApprovalSubmitResult {
  request_id: string;
  document_version_id: string | null;
  title: string;
  status: string;
  submitter_id: string;
  created_at: string;
}

/** KB 构建任务创建结果（对齐 `KbBuildJobResponse`；进度字段随 KB-03）。 */
export interface KbBuildJobResult {
  job_id: string;
  version_id: string;
  status: string;
  attempt: number;
  created_at: string;
}

export interface ApprovalsApi {
  /** 待办：全部 PENDING 审批单（`school.approval.todo`）。 */
  listTodo(query?: ApprovalListQuery): Promise<Page<ApprovalRequestView>>;
  /** 已办：与本人有过动作往来（含自己提交的）的单——撤销入口在这里。 */
  listDone(query?: ApprovalListQuery): Promise<Page<ApprovalRequestView>>;
  /** 抄送我的审批单（`school.approval.todo`）。 */
  listCc(query?: ApprovalListQuery): Promise<Page<ApprovalRequestView>>;
  getDetail(requestId: string): Promise<ApprovalDetailView>;
  /** 整体替换抄送人（仅 PENDING 且当前用户有编辑资格；最多 20 人）。 */
  replaceCc(requestId: string, userIds: string[]): Promise<ApprovalCcReplaceResult>;
  /** 抄送候选人远程搜索（只下发 id + 显示名）。 */
  listCcCandidates(
    requestId: string,
    query?: ApprovalCcCandidatesQuery,
  ): Promise<ApprovalCcCandidateList>;
  /** 超时配置列表（`school.approval.config`）。 */
  listApprovalTypeConfigs(): Promise<ApprovalTypeConfigView[]>;
  /** 更新某类型超时阈值（`school.approval.config`；理由必填）。 */
  updateApprovalTypeConfig(
    code: string,
    input: ApprovalTypeConfigUpdateInput,
  ): Promise<ApprovalTypeConfigView>;
  /** 通过（终态，不可撤销）。 */
  approve(requestId: string, input?: ApprovalDecideInput): Promise<ApprovalRequestView>;
  /** 驳回（终态；理由必填，后端 422 `REJECT_REASON_REQUIRED`）。 */
  reject(requestId: string, input: ApprovalDecideInput): Promise<ApprovalRequestView>;
  /** 提交人撤销自己的 PENDING 单（`school.kb.upload` 自助；非提交人 403）。 */
  cancel(requestId: string): Promise<ApprovalRequestView>;
  /** 提交 KB 版本审批（`school.kb.upload`；仅 `PENDING_APPROVAL`，409 `KB_NOT_SUBMITTABLE`/`APPROVAL_ALREADY_PENDING`）。 */
  submitKbVersion(versionId: string): Promise<KbApprovalSubmitResult>;
  /** 创建构建任务（`school.kb.build`；仅 `APPROVED`，409 `KB_NOT_APPROVED`/`BUILD_ALREADY_ACTIVE`）。 */
  createKbBuild(versionId: string): Promise<KbBuildJobResult>;
}

function jsonInit(method: string, body?: unknown): RequestInit {
  if (body === undefined) return { method };
  return {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
}

function listQuery(query: ApprovalListQuery = {}): string {
  return buildQuery({
    limit: query.limit,
    cursor: query.cursor,
    type_code: query.type_code,
    status: query.status,
  });
}

export function createApprovalsApi(session: { request: AuthSessionRequest }): ApprovalsApi {
  const request = session.request;

  return {
    async listTodo(query = {}) {
      return request<Page<ApprovalRequestView>>(`/api/v1/school/approvals/todo${listQuery(query)}`);
    },
    async listDone(query = {}) {
      return request<Page<ApprovalRequestView>>(`/api/v1/school/approvals/done${listQuery(query)}`);
    },
    async listCc(query = {}) {
      return request<Page<ApprovalRequestView>>(`/api/v1/school/approvals/cc${listQuery(query)}`);
    },
    async getDetail(requestId) {
      return request<ApprovalDetailView>(`/api/v1/school/approvals/${requestId}`);
    },
    async replaceCc(requestId, userIds) {
      return request<ApprovalCcReplaceResult>(`/api/v1/school/approvals/${requestId}/cc`, {
        ...jsonInit("PUT", { user_ids: userIds }),
      });
    },
    async listCcCandidates(requestId, query = {}) {
      const qs = buildQuery({ q: query.q, limit: query.limit });
      return request<ApprovalCcCandidateList>(
        `/api/v1/school/approvals/${requestId}/cc-candidates${qs}`,
      );
    },
    async listApprovalTypeConfigs() {
      return request<ApprovalTypeConfigView[]>("/api/v1/school/approval-types");
    },
    async updateApprovalTypeConfig(code, input) {
      return request<ApprovalTypeConfigView>(
        `/api/v1/school/approval-types/${encodeURIComponent(code)}`,
        jsonInit("PUT", input),
      );
    },
    async approve(requestId, input) {
      return request<ApprovalRequestView>(
        `/api/v1/school/approvals/${requestId}/approve`,
        jsonInit("POST", input ?? {}),
      );
    },
    async reject(requestId, input) {
      return request<ApprovalRequestView>(
        `/api/v1/school/approvals/${requestId}/reject`,
        jsonInit("POST", input),
      );
    },
    async cancel(requestId) {
      return request<ApprovalRequestView>(`/api/v1/school/approvals/${requestId}/cancel`, {
        method: "POST",
      });
    },
    async submitKbVersion(versionId) {
      return request<KbApprovalSubmitResult>(
        `/api/v1/school/kb/document-versions/${versionId}/submit-approval`,
        { method: "POST" },
      );
    },
    async createKbBuild(versionId) {
      return request<KbBuildJobResult>(`/api/v1/school/kb/document-versions/${versionId}/build`, {
        method: "POST",
      });
    },
  };
}
