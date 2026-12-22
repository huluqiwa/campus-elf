import type { Page, Route } from "@playwright/test";

import { DEFAULT_ACTOR_USER_ID } from "./rbac-mock";

// e2e 根 tsconfig 不解析 workspace 包别名：这里按 api-client 契约手写同形测试类型。

export interface TerminationEventView {
  event_type: string;
  created_at: string;
  actor_id: string | null;
  actor_display_name: string | null;
  reason: string | null;
}

export interface TerminationDetailView {
  id: string;
  status: string;
  initiator_type: string;
  subject_user_id: string;
  subject_display_name: string | null;
  subject_user_type: string | null;
  requested_by: string;
  requested_by_display_name: string | null;
  retention_end_at: string | null;
  created_at: string;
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

export interface TerminationListItemView {
  id: string;
  status: string;
  initiator_type: string;
  subject_user_id: string;
  subject_display_name: string | null;
  subject_user_type: string | null;
  requested_by: string;
  requested_by_display_name: string | null;
  retention_end_at: string | null;
  created_at: string;
}

export interface MyTerminationEventView {
  event_type: string;
  created_at: string;
}

export interface MyTerminationView {
  id: string;
  status: string;
  initiator_type: string;
  retention_start_at: string | null;
  retention_end_at: string | null;
  freeze_started_at: string | null;
  appeal_submitted_at: string | null;
  created_at: string;
  reject_reason: string | null;
  events: MyTerminationEventView[];
}

export interface TerminationSubjectCandidateView {
  id: string;
  display_name: string | null;
  user_type: string;
}

/**
 * 账号删除/撤权接口 mock（M5-DEL-UI）：有状态的 B 端列表/详情/候选/发起/冻结/解冻/申诉复核
 * 与 C 端本人进度/自助提交/申诉。
 *
 * 契约对齐 `app/api/account_terminations.py` 与 `app/termination/service.py`：
 * - 写方法必须带 `Idempotency-Key`（缺省 422 IDEMPOTENCY_KEY_REQUIRED）；
 * - 状态门禁：仅 RETENTION_READONLY 可冻结/申诉，仅 FROZEN 可解冻，仅 APPEALED 可复核；
 * - 跨租/不存在详情统一 404 ACCOUNT_TERMINATION_NOT_FOUND；
 * - 候选 `GET /school/account-terminations/subject-candidates?q=&limit=` 返回 id/display_name/user_type；
 * - 判据手抄后端（TD-253 口径），真实栈由集成/业务测试兜底。
 */

export const SELF = DEFAULT_ACTOR_USER_ID;

export interface TerminationApiFailure {
  status: number;
  code: string;
  message: string;
}

export interface FailurePlan extends TerminationApiFailure {
  times?: number;
}

export interface TerminationMockCaptures {
  listUrls: string[];
  detailIds: string[];
  candidateUrls: string[];
  submitCalls: { body: Record<string, unknown>; idempotencyKey: string | null }[];
  freezeCalls: { id: string; body: Record<string, unknown>; idempotencyKey: string | null }[];
  unfreezeCalls: { id: string; body: Record<string, unknown>; idempotencyKey: string | null }[];
  reviewCalls: { id: string; body: Record<string, unknown>; idempotencyKey: string | null }[];
  campusListCalls: string[];
  campusSubmitCalls: { body: Record<string, unknown>; idempotencyKey: string | null }[];
  campusAppealCalls: { body: Record<string, unknown>; idempotencyKey: string | null }[];
}

export interface TerminationMockOptions {
  terminations?: TerminationDetailView[];
  campus?: MyTerminationView[];
  candidates?: TerminationSubjectCandidateView[];
  bPageSize?: number;
  campusPageSize?: number;
  listFailRequests?: number[];
  campusFailRequests?: number[];
  detailMissingIds?: string[];
  submitFailure?: FailurePlan;
  freezeFailure?: FailurePlan;
  unfreezeFailure?: FailurePlan;
  reviewFailure?: FailurePlan;
  appealFailure?: FailurePlan;
  candidateFailure?: FailurePlan;
  campusSubmitFailure?: FailurePlan;
  campusAppealFailure?: FailurePlan;
}

export interface TerminationMock {
  captures: TerminationMockCaptures;
  state: {
    terminations: TerminationDetailView[];
    campus: MyTerminationView[];
  };
}

export function terminationDetail(
  overrides: Partial<TerminationDetailView> = {},
): TerminationDetailView {
  return {
    id: "term-1",
    status: "PENDING_APPROVAL",
    initiator_type: "ADMIN",
    subject_user_id: "subject-2",
    subject_display_name: "李同学",
    subject_user_type: "student",
    requested_by: "admin-1",
    requested_by_display_name: "管理员张",
    retention_end_at: null,
    created_at: "2026-12-22T08:00:00Z",
    reason: "违规撤权",
    approval_request_id: "apv-term-1",
    retention_start_at: null,
    freeze_started_at: null,
    freeze_reason: null,
    appeal_submitted_at: null,
    updated_at: "2026-12-22T08:00:00Z",
    events: [
      {
        event_type: "submitted",
        created_at: "2026-12-22T08:00:00Z",
        actor_id: "admin-1",
        actor_display_name: "管理员张",
        reason: "违规撤权",
      },
    ],
    proof_generated_at: null,
    proof_backup_expiry_at: null,
    ...overrides,
  };
}

export const FIXTURE_TERMINATIONS: TerminationDetailView[] = [
  terminationDetail({
    id: "term-pending",
    status: "PENDING_APPROVAL",
    subject_user_id: "subject-2",
    subject_display_name: "李同学",
    reason: "违规撤权",
    approval_request_id: "apv-term-1",
  }),
  terminationDetail({
    id: "term-retention",
    status: "RETENTION_READONLY",
    subject_user_id: "subject-3",
    subject_display_name: "王同学",
    subject_user_type: "teacher",
    reason: "长期未返校",
    approval_request_id: "apv-term-2",
    retention_start_at: "2026-12-22T09:00:00Z",
    retention_end_at: "2026-12-27T09:00:00Z",
    created_at: "2026-12-21T08:00:00Z",
    updated_at: "2026-12-22T09:00:00Z",
    events: [
      {
        event_type: "submitted",
        created_at: "2026-12-21T08:00:00Z",
        actor_id: "admin-1",
        actor_display_name: "管理员张",
        reason: "长期未返校",
      },
      {
        event_type: "approved",
        created_at: "2026-12-22T09:00:00Z",
        actor_id: "admin-2",
        actor_display_name: "校方管理员",
        reason: null,
      },
    ],
  }),
  terminationDetail({
    id: "term-frozen",
    status: "FROZEN",
    subject_user_id: "subject-4",
    subject_display_name: "赵同学",
    reason: "离校手续未清",
    approval_request_id: "apv-term-3",
    retention_start_at: "2026-12-20T09:00:00Z",
    retention_end_at: "2026-12-25T09:00:00Z",
    freeze_started_at: "2026-12-22T10:00:00Z",
    freeze_reason: "本人提出异议，转人工复核",
    created_at: "2026-12-20T08:00:00Z",
    updated_at: "2026-12-22T10:00:00Z",
    events: [
      {
        event_type: "submitted",
        created_at: "2026-12-20T08:00:00Z",
        actor_id: "admin-1",
        actor_display_name: "管理员张",
        reason: "离校手续未清",
      },
      {
        event_type: "approved",
        created_at: "2026-12-20T09:00:00Z",
        actor_id: "admin-2",
        actor_display_name: "校方管理员",
        reason: null,
      },
      {
        event_type: "frozen",
        created_at: "2026-12-22T10:00:00Z",
        actor_id: SELF,
        actor_display_name: "我",
        reason: "本人提出异议，转人工复核",
      },
    ],
  }),
  terminationDetail({
    id: "term-appealed",
    status: "APPEALED",
    subject_user_id: "subject-5",
    subject_display_name: "钱同学",
    subject_user_type: "teacher",
    reason: "违规操作",
    approval_request_id: "apv-term-4",
    retention_start_at: "2026-12-19T09:00:00Z",
    retention_end_at: "2026-12-24T09:00:00Z",
    appeal_submitted_at: "2026-12-22T11:00:00Z",
    created_at: "2026-12-19T08:00:00Z",
    updated_at: "2026-12-22T11:00:00Z",
    events: [
      {
        event_type: "submitted",
        created_at: "2026-12-19T08:00:00Z",
        actor_id: "admin-1",
        actor_display_name: "管理员张",
        reason: "违规操作",
      },
      {
        event_type: "approved",
        created_at: "2026-12-19T09:00:00Z",
        actor_id: "admin-2",
        actor_display_name: "校方管理员",
        reason: null,
      },
      {
        event_type: "appealed",
        created_at: "2026-12-22T11:00:00Z",
        actor_id: "subject-5",
        actor_display_name: "钱同学",
        reason: "操作有误，申请复核",
      },
    ],
  }),
];

export const FIXTURE_TERMINATION_CANDIDATES: TerminationSubjectCandidateView[] = [
  { id: "subject-2", display_name: "李同学", user_type: "student" },
  { id: "subject-3", display_name: "王老师", user_type: "teacher" },
  { id: "subject-4", display_name: null, user_type: "teacher" },
];

export const FIXTURE_CAMPUS_TERMINATIONS: MyTerminationView[] = [
  {
    id: "c-retention",
    status: "RETENTION_READONLY",
    initiator_type: "ADMIN",
    retention_start_at: "2026-12-21T09:00:00Z",
    retention_end_at: "2026-12-26T09:00:00Z",
    freeze_started_at: null,
    appeal_submitted_at: null,
    created_at: "2026-12-20T08:00:00Z",
    reject_reason: null,
    events: [
      { event_type: "submitted", created_at: "2026-12-20T08:00:00Z" },
      { event_type: "approved", created_at: "2026-12-21T09:00:00Z" },
    ],
  },
  {
    id: "c-rejected",
    status: "REJECTED",
    initiator_type: "SELF",
    retention_start_at: null,
    retention_end_at: null,
    freeze_started_at: null,
    appeal_submitted_at: null,
    created_at: "2026-12-18T08:00:00Z",
    reject_reason: "材料不足",
    events: [
      { event_type: "submitted", created_at: "2026-12-18T08:00:00Z" },
      { event_type: "rejected", created_at: "2026-12-19T09:00:00Z" },
    ],
  },
  {
    id: "c-revoked",
    status: "REJECTED",
    initiator_type: "SELF",
    retention_start_at: "2026-12-10T09:00:00Z",
    retention_end_at: "2026-12-15T09:00:00Z",
    freeze_started_at: null,
    appeal_submitted_at: "2026-12-12T09:00:00Z",
    created_at: "2026-12-09T08:00:00Z",
    reject_reason: null,
    events: [
      { event_type: "submitted", created_at: "2026-12-09T08:00:00Z" },
      { event_type: "approved", created_at: "2026-12-10T09:00:00Z" },
      { event_type: "appealed", created_at: "2026-12-12T09:00:00Z" },
      { event_type: "appeal_revoked", created_at: "2026-12-13T09:00:00Z" },
    ],
  },
];

function json(route: Route, status: number, body: unknown): Promise<void> {
  return route.fulfill({
    status,
    contentType: "application/json",
    body: JSON.stringify(body),
  });
}

function errorBody(failure: TerminationApiFailure): { detail: { code: string; message: string } } {
  return { detail: { code: failure.code, message: failure.message } };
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

function toListItem(item: TerminationDetailView): TerminationListItemView {
  return {
    id: item.id,
    status: item.status,
    initiator_type: item.initiator_type,
    subject_user_id: item.subject_user_id,
    subject_display_name: item.subject_display_name,
    subject_user_type: item.subject_user_type,
    requested_by: item.requested_by,
    requested_by_display_name: item.requested_by_display_name,
    retention_end_at: item.retention_end_at,
    created_at: item.created_at,
  };
}

function toSubmitView(item: TerminationDetailView, replayed: boolean) {
  return {
    id: item.id,
    status: item.status,
    initiator_type: item.initiator_type,
    subject_user_id: item.subject_user_id,
    requested_by: item.requested_by,
    approval_request_id: item.approval_request_id,
    retention_start_at: item.retention_start_at,
    retention_end_at: item.retention_end_at,
    created_at: item.created_at,
    replayed,
  };
}

function toSubmitViewFromCampus(item: MyTerminationView, replayed: boolean) {
  return {
    id: item.id,
    status: item.status,
    initiator_type: item.initiator_type,
    subject_user_id: SELF,
    requested_by: SELF,
    approval_request_id: null,
    retention_start_at: item.retention_start_at,
    retention_end_at: item.retention_end_at,
    created_at: item.created_at,
    replayed,
  };
}

export async function mockTerminationApi(
  page: Page,
  options: TerminationMockOptions = {},
): Promise<TerminationMock> {
  const state = {
    terminations: (options.terminations ?? FIXTURE_TERMINATIONS).map((item) => ({
      ...item,
      events: item.events.map((event) => ({ ...event })),
    })),
    campus: (options.campus ?? FIXTURE_CAMPUS_TERMINATIONS).map((item) => ({
      ...item,
      events: item.events.map((event) => ({ ...event })),
    })),
  };
  const candidates = (options.candidates ?? FIXTURE_TERMINATION_CANDIDATES).map((item) => ({
    ...item,
  }));
  const captures: TerminationMockCaptures = {
    listUrls: [],
    detailIds: [],
    candidateUrls: [],
    submitCalls: [],
    freezeCalls: [],
    unfreezeCalls: [],
    reviewCalls: [],
    campusListCalls: [],
    campusSubmitCalls: [],
    campusAppealCalls: [],
  };

  const failures: Record<string, FailurePlan | null> = {
    submit: options.submitFailure
      ? { ...options.submitFailure, times: options.submitFailure.times ?? 1 }
      : null,
    freeze: options.freezeFailure
      ? { ...options.freezeFailure, times: options.freezeFailure.times ?? 1 }
      : null,
    unfreeze: options.unfreezeFailure
      ? { ...options.unfreezeFailure, times: options.unfreezeFailure.times ?? 1 }
      : null,
    review: options.reviewFailure
      ? { ...options.reviewFailure, times: options.reviewFailure.times ?? 1 }
      : null,
    appeal: options.appealFailure
      ? { ...options.appealFailure, times: options.appealFailure.times ?? 1 }
      : null,
    candidate: options.candidateFailure
      ? { ...options.candidateFailure, times: options.candidateFailure.times ?? 1 }
      : null,
    campusSubmit: options.campusSubmitFailure
      ? { ...options.campusSubmitFailure, times: options.campusSubmitFailure.times ?? 1 }
      : null,
    campusAppeal: options.campusAppealFailure
      ? { ...options.campusAppealFailure, times: options.campusAppealFailure.times ?? 1 }
      : null,
  };

  function consumeFailure(key: string): FailurePlan | null {
    const plan = failures[key];
    if (!plan) return null;
    const remaining = plan.times ?? 1;
    if (remaining <= 0) {
      failures[key] = null;
      return null;
    }
    if (remaining <= 1) failures[key] = null;
    else failures[key] = { ...plan, times: remaining - 1 };
    return plan;
  }

  let listRequests = 0;
  let campusRequests = 0;
  let createdSequence = 0;
  const listFails = new Set(options.listFailRequests ?? []);
  const campusFails = new Set(options.campusFailRequests ?? []);
  const detailMissing = new Set(options.detailMissingIds ?? []);
  const bPageSize = options.bPageSize ?? 20;
  const campusPageSize = options.campusPageSize ?? 20;

  await page.route("**/api/v1/school/account-terminations**", async (route) => {
    const request = route.request();
    const method = request.method();
    const url = new URL(request.url());
    const pathname = url.pathname;
    const prefix = "/api/v1/school/account-terminations";

    if (method === "GET" && pathname.endsWith(`${prefix}/subject-candidates`)) {
      captures.candidateUrls.push(`${pathname}${url.search}`);
      const failed = consumeFailure("candidate");
      if (failed) return json(route, failed.status, errorBody(failed));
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

    if (method === "GET" && pathname === prefix) {
      listRequests += 1;
      captures.listUrls.push(`${pathname}${url.search}`);
      if (listFails.has(listRequests)) {
        return json(route, 500, { detail: "申请列表加载失败" });
      }
      const status = url.searchParams.get("status");
      const initiator = url.searchParams.get("initiator_type");
      const filtered = state.terminations.filter((item) => {
        if (status && item.status !== status) return false;
        if (initiator && item.initiator_type !== initiator) return false;
        return true;
      });
      const { page: items, nextCursor } = paginate(
        filtered,
        url.searchParams.get("cursor"),
        bPageSize,
      );
      return json(route, 200, { items: items.map(toListItem), next_cursor: nextCursor });
    }

    if (method === "POST" && pathname === prefix) {
      const body = (request.postDataJSON() ?? {}) as Record<string, unknown>;
      const idempotencyKey = request.headers()["idempotency-key"] ?? null;
      captures.submitCalls.push({ body, idempotencyKey });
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
      const failed = consumeFailure("submit");
      if (failed) return json(route, failed.status, errorBody(failed));
      const subjectId = String(body.subject_user_id ?? "");
      const candidate = candidates.find((item) => item.id === subjectId);
      if (!candidate) {
        return json(
          route,
          404,
          errorBody({
            status: 404,
            code: "ACCOUNT_TERMINATION_SUBJECT_NOT_FOUND",
            message: "目标账号不存在或已不在本校",
          }),
        );
      }
      const reason = typeof body.reason === "string" ? body.reason : "";
      if (!reason.trim()) {
        return json(
          route,
          422,
          errorBody({
            status: 422,
            code: "ACCOUNT_TERMINATION_REASON_INVALID",
            message: "理由必填且不能超过 500 个字",
          }),
        );
      }
      createdSequence += 1;
      const created: TerminationDetailView = terminationDetail({
        id: `term-new-${createdSequence}`,
        status: "PENDING_APPROVAL",
        initiator_type: "ADMIN",
        subject_user_id: candidate.id,
        subject_display_name: candidate.display_name,
        subject_user_type: candidate.user_type,
        requested_by: SELF,
        requested_by_display_name: "管理员张",
        reason: reason.trim(),
        approval_request_id: `apv-new-${createdSequence}`,
        created_at: "2026-12-22T12:00:00Z",
        updated_at: "2026-12-22T12:00:00Z",
        events: [
          {
            event_type: "submitted",
            created_at: "2026-12-22T12:00:00Z",
            actor_id: SELF,
            actor_display_name: "管理员张",
            reason: reason.trim(),
          },
        ],
      });
      state.terminations.unshift(created);
      return json(route, 201, toSubmitView(created, false));
    }

    const actionMatch = new RegExp(`^${prefix}/([^/]+)/(freeze|unfreeze|appeal-review)$`).exec(
      pathname,
    );
    if (method === "POST" && actionMatch) {
      const terminationId = decodeURIComponent(actionMatch[1] ?? "");
      const action = actionMatch[2];
      const body = (request.postDataJSON() ?? {}) as Record<string, unknown>;
      const idempotencyKey = request.headers()["idempotency-key"] ?? null;
      if (action === "freeze")
        captures.freezeCalls.push({ id: terminationId, body, idempotencyKey });
      else if (action === "unfreeze") {
        captures.unfreezeCalls.push({ id: terminationId, body, idempotencyKey });
      } else {
        captures.reviewCalls.push({ id: terminationId, body, idempotencyKey });
      }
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
      const failureKey =
        action === "freeze" ? "freeze" : action === "unfreeze" ? "unfreeze" : "review";
      const failed = consumeFailure(failureKey);
      if (failed) return json(route, failed.status, errorBody(failed));
      const item = state.terminations.find((entry) => entry.id === terminationId);
      if (!item) {
        return json(
          route,
          404,
          errorBody({
            status: 404,
            code: "ACCOUNT_TERMINATION_NOT_FOUND",
            message: "申请不存在或已不可见",
          }),
        );
      }
      const reason = typeof body.reason === "string" ? body.reason.trim() : "";
      if (!reason) {
        return json(
          route,
          422,
          errorBody({
            status: 422,
            code: "ACCOUNT_TERMINATION_REASON_INVALID",
            message: "理由必填且不能超过 500 个字",
          }),
        );
      }
      if (action === "freeze") {
        if (item.status !== "RETENTION_READONLY") {
          return json(
            route,
            409,
            errorBody({
              status: 409,
              code: "ACCOUNT_TERMINATION_NOT_FREEZABLE",
              message: "该申请当前不能冻结",
            }),
          );
        }
        item.status = "FROZEN";
        item.freeze_started_at = "2026-12-22T12:30:00Z";
        item.freeze_reason = reason;
        item.updated_at = "2026-12-22T12:30:00Z";
        item.events.push({
          event_type: "frozen",
          created_at: "2026-12-22T12:30:00Z",
          actor_id: SELF,
          actor_display_name: "管理员张",
          reason,
        });
        return json(route, 200, toSubmitView(item, false));
      }
      if (action === "unfreeze") {
        if (item.status !== "FROZEN") {
          return json(
            route,
            409,
            errorBody({
              status: 409,
              code: "ACCOUNT_TERMINATION_NOT_FROZEN",
              message: "该申请当前不在冻结状态",
            }),
          );
        }
        const extendRaw = body.extend_days;
        if (
          typeof extendRaw !== "number" ||
          !Number.isInteger(extendRaw) ||
          extendRaw < 0 ||
          extendRaw > 30
        ) {
          return json(
            route,
            422,
            errorBody({
              status: 422,
              code: "ACCOUNT_TERMINATION_EXTEND_INVALID",
              message: "顺延天数需为 0–30 的整数",
            }),
          );
        }
        item.status = "RETENTION_READONLY";
        item.freeze_started_at = null;
        item.freeze_reason = null;
        if (item.retention_end_at && extendRaw > 0) {
          const base = new Date(item.retention_end_at);
          base.setUTCDate(base.getUTCDate() + extendRaw);
          item.retention_end_at = base.toISOString();
        }
        item.updated_at = "2026-12-22T12:40:00Z";
        item.events.push({
          event_type: "unfrozen",
          created_at: "2026-12-22T12:40:00Z",
          actor_id: SELF,
          actor_display_name: "管理员张",
          reason,
        });
        return json(route, 200, toSubmitView(item, false));
      }
      if (item.status !== "APPEALED") {
        return json(
          route,
          409,
          errorBody({
            status: 409,
            code: "ACCOUNT_TERMINATION_NOT_APPEALED",
            message: "该申请当前没有待复核的申诉",
          }),
        );
      }
      const decision = body.decision;
      if (decision !== "maintain" && decision !== "revoke") {
        return json(
          route,
          422,
          errorBody({
            status: 422,
            code: "ACCOUNT_TERMINATION_DECISION_INVALID",
            message: "申诉复核决定不合法",
          }),
        );
      }
      if (decision === "revoke") {
        item.status = "REJECTED";
        item.updated_at = "2026-12-22T12:50:00Z";
        item.events.push({
          event_type: "appeal_revoked",
          created_at: "2026-12-22T12:50:00Z",
          actor_id: SELF,
          actor_display_name: "管理员张",
          reason,
        });
      } else {
        item.status = "RETENTION_READONLY";
        item.updated_at = "2026-12-22T12:50:00Z";
        item.events.push({
          event_type: "appeal_maintained",
          created_at: "2026-12-22T12:50:00Z",
          actor_id: SELF,
          actor_display_name: "管理员张",
          reason,
        });
      }
      return json(route, 200, toSubmitView(item, false));
    }

    if (method === "GET" && pathname.startsWith(`${prefix}/`)) {
      const terminationId = decodeURIComponent(pathname.slice(prefix.length + 1));
      if (terminationId.includes("/")) return json(route, 404, { detail: "未匹配的账号终止接口" });
      captures.detailIds.push(terminationId);
      if (detailMissing.has(terminationId)) {
        return json(
          route,
          404,
          errorBody({
            status: 404,
            code: "ACCOUNT_TERMINATION_NOT_FOUND",
            message: "申请不存在或已不可见",
          }),
        );
      }
      const item = state.terminations.find((entry) => entry.id === terminationId);
      if (!item) {
        return json(
          route,
          404,
          errorBody({
            status: 404,
            code: "ACCOUNT_TERMINATION_NOT_FOUND",
            message: "申请不存在或已不可见",
          }),
        );
      }
      return json(route, 200, item);
    }

    return json(route, 404, { detail: "未匹配的账号终止管理接口" });
  });

  await page.route("**/api/v1/campus/account-termination**", async (route) => {
    const request = route.request();
    const method = request.method();
    const url = new URL(request.url());
    const pathname = url.pathname;

    if (method === "GET" && pathname.endsWith("/api/v1/campus/account-termination/me")) {
      campusRequests += 1;
      captures.campusListCalls.push(`${pathname}${url.search}`);
      if (campusFails.has(campusRequests)) {
        return json(route, 500, { detail: "申请进度加载失败" });
      }
      const { page: items, nextCursor } = paginate(
        state.campus,
        url.searchParams.get("cursor"),
        campusPageSize,
      );
      return json(route, 200, { items, next_cursor: nextCursor });
    }

    if (method === "POST" && pathname.endsWith("/api/v1/campus/account-termination/appeal")) {
      const body = (request.postDataJSON() ?? {}) as Record<string, unknown>;
      const idempotencyKey = request.headers()["idempotency-key"] ?? null;
      captures.campusAppealCalls.push({ body, idempotencyKey });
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
      const failed = consumeFailure("campusAppeal");
      if (failed) return json(route, failed.status, errorBody(failed));
      const reason = typeof body.reason === "string" ? body.reason.trim() : "";
      if (!reason || Array.from(reason).length > 500) {
        return json(
          route,
          422,
          errorBody({
            status: 422,
            code: "ACCOUNT_TERMINATION_REASON_INVALID",
            message: "理由必填且不能超过 500 个字",
          }),
        );
      }
      const target = state.campus.find((item) => item.status === "RETENTION_READONLY");
      if (!target) {
        return json(
          route,
          409,
          errorBody({
            status: 409,
            code: "ACCOUNT_TERMINATION_NOT_APPEALABLE",
            message: "当前没有可申诉的保留期申请",
          }),
        );
      }
      target.status = "APPEALED";
      target.appeal_submitted_at = "2026-12-22T13:00:00Z";
      target.events.push({ event_type: "appealed", created_at: "2026-12-22T13:00:00Z" });
      return json(route, 200, toSubmitViewFromCampus(target, false));
    }

    if (method === "POST" && pathname.endsWith("/api/v1/campus/account-termination")) {
      const body = (request.postDataJSON() ?? {}) as Record<string, unknown>;
      const idempotencyKey = request.headers()["idempotency-key"] ?? null;
      captures.campusSubmitCalls.push({ body, idempotencyKey });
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
      const failed = consumeFailure("campusSubmit");
      if (failed) return json(route, failed.status, errorBody(failed));
      const reason = body.reason;
      if (typeof reason === "string" && Array.from(reason.trim()).length > 500) {
        return json(
          route,
          422,
          errorBody({
            status: 422,
            code: "ACCOUNT_TERMINATION_REASON_INVALID",
            message: "理由不能超过 500 个字",
          }),
        );
      }
      if (
        state.campus.some((item) =>
          ["REQUESTED", "PENDING_APPROVAL", "RETENTION_READONLY", "APPEALED", "FROZEN"].includes(
            item.status,
          ),
        )
      ) {
        return json(
          route,
          409,
          errorBody({
            status: 409,
            code: "ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS",
            message: "已有进行中的账号删除/撤权申请",
          }),
        );
      }
      const created: MyTerminationView = {
        id: "c-new-1",
        status: "PENDING_APPROVAL",
        initiator_type: "SELF",
        retention_start_at: null,
        retention_end_at: null,
        freeze_started_at: null,
        appeal_submitted_at: null,
        created_at: "2026-12-22T13:10:00Z",
        reject_reason: null,
        events: [{ event_type: "submitted", created_at: "2026-12-22T13:10:00Z" }],
      };
      state.campus.unshift(created);
      return json(route, 201, toSubmitViewFromCampus(created, false));
    }

    return json(route, 404, { detail: "未匹配的 C 端账号终止接口" });
  });

  return { captures, state };
}
