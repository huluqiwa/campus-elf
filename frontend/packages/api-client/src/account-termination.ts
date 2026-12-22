/** 账号删除/撤权域 API（M5-DEL-UI）。
 *
 * 与后端 `app/api/account_terminations.py` 响应模型一一对齐；
 * 新增只读端点（C 端本人进度、B 端列表/详情/管理员候选）与既有 5 个写端点
 * （自助提交、申诉、管理员发起、冻结、解冻、申诉复核）集中在本模块。
 * 所有错误由后端裁决并以 `{code, message}` 返回，本模块只透传。
 */

import { buildQuery, type AuthSessionRequest } from "./org";

export type TerminationStatus =
  | "REQUESTED"
  | "PENDING_APPROVAL"
  | "PENDING_SAAS_REVIEW"
  | "RETENTION_READONLY"
  | "APPEALED"
  | "FROZEN"
  | "REJECTED"
  | "DELETED"
  | "ANONYMIZED"
  | "CANCELLED";

export interface MyTerminationEventView {
  event_type: string;
  created_at: string;
}

export interface MyTerminationView {
  id: string;
  status: TerminationStatus | string;
  initiator_type: string;
  retention_start_at: string | null;
  retention_end_at: string | null;
  freeze_started_at: string | null;
  appeal_submitted_at: string | null;
  created_at: string;
  reject_reason: string | null;
  events: MyTerminationEventView[];
}

export interface MyTerminationListResponse {
  items: MyTerminationView[];
  next_cursor: string | null;
}

export interface TerminationListItemView {
  id: string;
  status: TerminationStatus | string;
  initiator_type: string;
  subject_user_id: string;
  subject_display_name: string | null;
  subject_user_type: string | null;
  requested_by: string;
  requested_by_display_name: string | null;
  retention_end_at: string | null;
  created_at: string;
}

export interface TerminationListResponse {
  items: TerminationListItemView[];
  next_cursor: string | null;
}

export interface TerminationEventView {
  event_type: string;
  created_at: string;
  actor_id: string | null;
  actor_display_name: string | null;
  reason: string | null;
}

export interface TerminationDetailView extends TerminationListItemView {
  reason: string | null;
  approval_request_id: string | null;
  retention_start_at: string | null;
  freeze_started_at: string | null;
  freeze_reason: string | null;
  appeal_submitted_at: string | null;
  updated_at: string;
  events: TerminationEventView[];
  proof_generated_at: string | null;
  proof_backup_expiry_at: string | null;
}

export interface TerminationSubjectCandidateView {
  id: string;
  display_name: string | null;
  user_type: string;
}

export interface TerminationSubjectCandidateList {
  items: TerminationSubjectCandidateView[];
  has_more: boolean;
}

export interface AccountTerminationSubmitView {
  id: string;
  status: TerminationStatus | string;
  initiator_type: string;
  subject_user_id: string;
  requested_by: string;
  approval_request_id: string | null;
  retention_start_at: string | null;
  retention_end_at: string | null;
  created_at: string;
  replayed: boolean;
}

export interface TerminationListQuery {
  limit?: number;
  cursor?: string | null;
}

export interface SchoolTerminationListQuery extends TerminationListQuery {
  status?: string | null;
  initiator_type?: string | null;
}

export interface TerminationSubjectCandidatesQuery {
  q?: string | null;
  limit?: number;
}

export interface SubmitSelfTerminationInput {
  reason?: string | null;
}

export interface SubmitSelfAppealInput {
  reason: string;
}

export interface SubmitAdminTerminationInput {
  subjectUserId: string;
  reason: string;
}

export interface FreezeTerminationInput {
  reason: string;
}

export interface UnfreezeTerminationInput {
  reason: string;
  extendDays: number;
}

export type AppealReviewDecision = "maintain" | "revoke";

export interface ReviewAppealInput {
  decision: AppealReviewDecision;
  reason: string;
}

export interface AccountTerminationApi {
  /** C 端本人进度（只含自己作为被处理人的申请）。 */
  getMyAccountTermination(query?: TerminationListQuery): Promise<MyTerminationListResponse>;
  /** B 端申请列表（同租，支持状态/发起方式筛选与游标分页）。 */
  listSchoolAccountTerminations(
    query?: SchoolTerminationListQuery,
  ): Promise<TerminationListResponse>;
  /** B 端申请详情（同租；跨租/不存在 404）。 */
  getSchoolAccountTermination(terminationId: string): Promise<TerminationDetailView>;
  /** 管理员发起时的同租 active 非本人候选搜索。 */
  listTerminationSubjectCandidates(
    query?: TerminationSubjectCandidatesQuery,
  ): Promise<TerminationSubjectCandidateList>;
  /** C 端本人提交账号删除申请（必填幂等键）。 */
  submitSelfAccountTermination(
    input: SubmitSelfTerminationInput,
    idempotencyKey: string,
  ): Promise<AccountTerminationSubmitView>;
  /** C 端保留期只读本人提交申诉（必填幂等键）。 */
  submitSelfAccountTerminationAppeal(
    input: SubmitSelfAppealInput,
    idempotencyKey: string,
  ): Promise<AccountTerminationSubmitView>;
  /** B 端管理员对同租其他账号发起撤权/删除申请（必填幂等键）。 */
  submitAdminAccountTermination(
    input: SubmitAdminTerminationInput,
    idempotencyKey: string,
  ): Promise<AccountTerminationSubmitView>;
  /** 冻结保留期倒计时（必填幂等键）。 */
  freezeSchoolAccountTermination(
    terminationId: string,
    input: FreezeTerminationInput,
    idempotencyKey: string,
  ): Promise<AccountTerminationSubmitView>;
  /** 冻结复核恢复并可选顺延保留期（必填幂等键）。 */
  unfreezeSchoolAccountTermination(
    terminationId: string,
    input: UnfreezeTerminationInput,
    idempotencyKey: string,
  ): Promise<AccountTerminationSubmitView>;
  /** 处理本人申诉：维持或撤销（必填幂等键）。 */
  reviewSchoolAccountTerminationAppeal(
    terminationId: string,
    input: ReviewAppealInput,
    idempotencyKey: string,
  ): Promise<AccountTerminationSubmitView>;
}

function jsonInit(method: string, body: unknown, headers?: Record<string, string>): RequestInit {
  return {
    method,
    headers: { "Content-Type": "application/json", ...(headers ?? {}) },
    body: JSON.stringify(body),
  };
}

function idempotentInit(body: unknown, idempotencyKey: string): RequestInit {
  return jsonInit("POST", body, { "Idempotency-Key": idempotencyKey });
}

export function createAccountTerminationApi(session: {
  request: AuthSessionRequest;
}): AccountTerminationApi {
  const request = session.request;

  return {
    async getMyAccountTermination(query = {}) {
      const qs = buildQuery({ limit: query.limit, cursor: query.cursor });
      return request<MyTerminationListResponse>(`/api/v1/campus/account-termination/me${qs}`);
    },

    async listSchoolAccountTerminations(query = {}) {
      const qs = buildQuery({
        status: query.status,
        initiator_type: query.initiator_type,
        limit: query.limit,
        cursor: query.cursor,
      });
      return request<TerminationListResponse>(`/api/v1/school/account-terminations${qs}`);
    },

    async getSchoolAccountTermination(terminationId) {
      return request<TerminationDetailView>(`/api/v1/school/account-terminations/${terminationId}`);
    },

    async listTerminationSubjectCandidates(query = {}) {
      const qs = buildQuery({ q: query.q, limit: query.limit });
      return request<TerminationSubjectCandidateList>(
        `/api/v1/school/account-terminations/subject-candidates${qs}`,
      );
    },

    async submitSelfAccountTermination(input, idempotencyKey) {
      const payload: Record<string, unknown> = {};
      if (input.reason !== undefined) payload.reason = input.reason;
      return request<AccountTerminationSubmitView>(
        "/api/v1/campus/account-termination",
        idempotentInit(payload, idempotencyKey),
      );
    },

    async submitSelfAccountTerminationAppeal(input, idempotencyKey) {
      return request<AccountTerminationSubmitView>(
        "/api/v1/campus/account-termination/appeal",
        idempotentInit({ reason: input.reason }, idempotencyKey),
      );
    },

    async submitAdminAccountTermination(input, idempotencyKey) {
      return request<AccountTerminationSubmitView>(
        "/api/v1/school/account-terminations",
        idempotentInit(
          { subject_user_id: input.subjectUserId, reason: input.reason },
          idempotencyKey,
        ),
      );
    },

    async freezeSchoolAccountTermination(terminationId, input, idempotencyKey) {
      return request<AccountTerminationSubmitView>(
        `/api/v1/school/account-terminations/${terminationId}/freeze`,
        idempotentInit({ reason: input.reason }, idempotencyKey),
      );
    },

    async unfreezeSchoolAccountTermination(terminationId, input, idempotencyKey) {
      return request<AccountTerminationSubmitView>(
        `/api/v1/school/account-terminations/${terminationId}/unfreeze`,
        idempotentInit({ reason: input.reason, extend_days: input.extendDays }, idempotencyKey),
      );
    },

    async reviewSchoolAccountTerminationAppeal(terminationId, input, idempotencyKey) {
      return request<AccountTerminationSubmitView>(
        `/api/v1/school/account-terminations/${terminationId}/appeal-review`,
        idempotentInit({ decision: input.decision, reason: input.reason }, idempotencyKey),
      );
    },
  };
}
