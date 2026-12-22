import type { Page, Route } from "@playwright/test";

import { DEFAULT_ACTOR_USER_ID } from "./rbac-mock";
import type { KbDocumentFixture } from "./kb-mock";

/**
 * 审批中心接口 mock（M3 KB-02B）：有状态的 待办/已办/详情/通过/驳回/撤销 + KB 侧提交审批与建构建。
 *
 * **TD-253 口径**：判据手抄后端（每条注释以**函数名**为锚点），后端改了这里不会红，收口靠未来的全栈 E2E（TD-292）。
 * 对齐的契约（`app/api/school_approvals.py`、`app/approval/service.py`）：
 * - decide 判据顺序（`service.py::decide_request`）：404 → 非 PENDING 409 `APPROVAL_ALREADY_DECIDED`
 *   （detail 带 `status`/`result`）→ 自批 403 `SELF_APPROVAL_FORBIDDEN`（提交人**或**上传者，
 *   `forbidden_actor_ids=(submitter_id, version.created_by)`）→ 驳回空理由 422 `REJECT_REASON_REQUIRED`；
 * - cancel 判据顺序（`service.py::cancel_request`）：404 → 非 PENDING 409 → 非提交人 403
 *   `APPROVAL_CANCEL_FORBIDDEN`；
 * - 提交审批（`school_kb.py`）：按 `current_version.id` 找文档 404 `VERSION_NOT_FOUND` →
 *   非 `PENDING_APPROVAL` 409 `KB_NOT_SUBMITTABLE` → 已有 PENDING 单 409 `APPROVAL_ALREADY_PENDING`；
 * - 创建构建：非 `APPROVED` 409 `KB_NOT_APPROVED` → 已有活跃任务 409 `BUILD_ALREADY_ACTIVE`；
 * - done = 与本人有过**任何**动作往来的单（`service.py::list_done` 的子查询定义）。
 */

/** mock 世界里的当前登录人（与 auth-mock 的默认 userId 一致；rbac-mock 同源常量）。 */
export const SELF = DEFAULT_ACTOR_USER_ID;

export interface ApprovalActionFixture {
  id: string;
  actor_id: string;
  action: string;
  reason: string | null;
  created_at: string;
}

export interface ApprovalStepFixture {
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

export interface ApprovalRequestFixture {
  id: string;
  type_code: string;
  title: string;
  status: string;
  result: string | null;
  reject_reason: string | null;
  submitter_id: string;
  document_version_id: string | null;
  leave_request_id: string | null;
  account_termination_request_id: string | null;
  payload: Record<string, unknown> | null;
  current_step: number;
  created_at: string;
  completed_at: string | null;
}

export interface ApprovalCcRecipientFixture {
  id: string;
  user_id: string;
  added_by: string;
  created_at: string;
  display_name: string | null;
}

export interface ApprovalCcCandidateFixture {
  id: string;
  display_name: string | null;
}

export interface ApprovalTypeConfigFixture {
  code: string;
  name: string;
  enabled: boolean;
  remind_after_hours: number;
  escalate_after_hours: number;
}

export interface ApprovalApiFailure {
  status: number;
  code: string;
  message: string;
  [key: string]: unknown;
}

export interface ApprovalMockCaptures {
  listUrls: string[];
  detailIds: string[];
  decideCalls: { id: string; action: string; body: unknown }[];
  cancelIds: string[];
  submitCalls: string[];
  buildCalls: string[];
  candidateUrls: string[];
  ccReplaceCalls: { id: string; body: unknown }[];
  typeConfigGetCalls: number;
  typeConfigUpdateCalls: { code: string; body: unknown }[];
}

export interface ApprovalMockOptions {
  requests?: ApprovalRequestFixture[];
  /** 提交审批/创建构建按 `current_version.id` 在这里找文档与状态（与 kb-mock 夹具同源）。 */
  documents?: KbDocumentFixture[];
  /** 第 N 次 todo/done/cc 请求返回 500（1 基），用于验证「数据可能不是最新」横幅。 */
  listFailOnRequest?: number;
  /** 这些 id 的**详情**请求返回 404（列表照常返回，模拟打开抽屉前单据被删/跨租）。 */
  detailMissingIds?: string[];
  /** 某单的步骤覆盖（提醒/升级时间戳等），键为审批单 id。 */
  stepsById?: Record<string, Partial<ApprovalStepFixture>[]>;
  /** 初始抄送人（键为审批单 id）。 */
  ccRecipients?: Record<string, ApprovalCcRecipientFixture[]>;
  /** 抄送候选池（默认 `FIXTURE_CC_CANDIDATES`）。 */
  ccCandidates?: ApprovalCcCandidateFixture[];
  /** PUT /cc 一次性失败（验证 403/409/422 服务端 message 与刷新）。 */
  ccReplaceFailure?: ApprovalApiFailure;
  /** 审批类型超时配置（默认 `FIXTURE_APPROVAL_TYPES`）。 */
  typeConfigs?: ApprovalTypeConfigFixture[];
  /** PUT /school/approval-types/{code} 一次性失败。 */
  typeConfigSaveFailure?: ApprovalApiFailure;
}

export interface ApprovalMock {
  captures: ApprovalMockCaptures;
  state: {
    requests: ApprovalRequestFixture[];
    actions: Map<string, ApprovalActionFixture[]>;
    steps: Map<string, ApprovalStepFixture[]>;
    ccRecipients: Map<string, ApprovalCcRecipientFixture[]>;
    typeConfigs: ApprovalTypeConfigFixture[];
    jobs: { job_id: string; version_id: string; status: string; attempt: number }[];
  };
}

export interface ApprovalRequestOverrides {
  id?: string;
  type_code?: string;
  title?: string;
  status?: string;
  result?: string | null;
  reject_reason?: string | null;
  submitter_id?: string;
  document_version_id?: string | null;
  leave_request_id?: string | null;
  account_termination_request_id?: string | null;
  payload?: Record<string, unknown> | null;
  created_at?: string;
  completed_at?: string | null;
}

const SUBMITTER_OTHER = "95000000-0000-0000-0000-000000000009";

/** 快照的最小形态（对齐后端 `_version_snapshot` 的键）。 */
export function approvalPayload(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    document_id: "60000000-0000-0000-0000-000000000001",
    document_title: "校园安全手册",
    tags: ["安全", "手册"],
    description: "校园安全制度汇编",
    version_id: "61000000-0000-0000-0000-000000000001",
    version_no: 2,
    source_filename: "校园安全手册.pdf",
    source_hash: "a".repeat(64),
    mime: "application/pdf",
    size_bytes: 2048,
    scan_engine: "clamav",
    scanned_at: "2026-11-06T09:00:00Z",
    created_by: SUBMITTER_OTHER,
    ...overrides,
  };
}

/** 请假单提交快照的最小形态（对齐后端 `leave/service.py` 的 payload 键）。 */
export function leaveApprovalPayload(
  overrides: Record<string, unknown> = {},
): Record<string, unknown> {
  return {
    leave_id: "80000000-0000-0000-0000-000000000001",
    student_name: "张三",
    student_no: "2026001",
    class_id: "70000000-0000-0000-0000-000000000001",
    class_name: "高一(1)班",
    reason: "因身体不适需要请假前往医院检查并居家休息两天，特此说明情况恳请批准。",
    days: 2,
    start_date: "2026-12-20",
    end_date: "2026-12-21",
    approver_id: "95000000-0000-0000-0000-000000000001",
    ...overrides,
  };
}

/** 账号删除/撤权审批快照的最小形态（对齐 `termination/service.py` 提交时写入的 payload 键）。 */
export function terminationApprovalPayload(
  overrides: Record<string, unknown> = {},
): Record<string, unknown> {
  return {
    subject_user_id: "95000000-0000-0000-0000-000000000031",
    subject_login_id: "2026001",
    subject_display_name: "李同学",
    initiator_type: "ADMIN",
    requested_by: "95000000-0000-0000-0000-000000000001",
    reason: "违规撤权",
    ...overrides,
  };
}

export function approvalRequest(overrides: ApprovalRequestOverrides = {}): ApprovalRequestFixture {
  return {
    id: "90000000-0000-0000-0000-000000000001",
    type_code: "KB_DOCUMENT",
    title: "知识库文档审批：校园安全手册",
    status: "PENDING",
    result: null,
    reject_reason: null,
    submitter_id: SUBMITTER_OTHER,
    document_version_id: "61000000-0000-0000-0000-000000000001",
    leave_request_id: null,
    account_termination_request_id: null,
    payload: approvalPayload(),
    current_step: 1,
    created_at: "2026-11-06T10:00:00Z",
    completed_at: null,
    ...overrides,
  };
}

export const FIXTURE_CC_CANDIDATES: ApprovalCcCandidateFixture[] = [
  { id: "95000000-0000-0000-0000-000000000021", display_name: "李老师" },
  { id: "95000000-0000-0000-0000-000000000022", display_name: "王老师" },
  { id: "95000000-0000-0000-0000-000000000023", display_name: "张主任" },
];

export const FIXTURE_APPROVAL_TYPES: ApprovalTypeConfigFixture[] = [
  {
    code: "KB_DOCUMENT",
    name: "知识库文档版本审批",
    enabled: true,
    remind_after_hours: 24,
    escalate_after_hours: 48,
  },
  {
    code: "LEAVE",
    name: "请假审批",
    enabled: true,
    remind_after_hours: 24,
    escalate_after_hours: 48,
  },
  {
    code: "ACCOUNT_TERMINATION",
    name: "账号删除/撤权审批",
    enabled: true,
    remind_after_hours: 24,
    escalate_after_hours: 48,
  },
];

/** 默认五条：待办两条（他人提交/自己提交）；已办四条——通过/驳回/撤销各一，
 * 加上 0002（自己提交的待办单）：done 按「任何动作往来」过滤，submit 也算（审查 m2）。 */
export const FIXTURE_APPROVAL_REQUESTS: ApprovalRequestFixture[] = [
  approvalRequest(),
  approvalRequest({
    id: "90000000-0000-0000-0000-000000000002",
    title: "知识库文档审批：开发样例",
    submitter_id: SELF,
    document_version_id: "61000000-0000-0000-0000-000000000003",
    payload: approvalPayload({
      document_id: "60000000-0000-0000-0000-000000000003",
      document_title: "开发样例",
      version_id: "61000000-0000-0000-0000-000000000003",
      version_no: 1,
      source_filename: "开发样例.md",
      mime: "text/markdown",
      size_bytes: 128,
      scan_engine: "dev-skip",
      created_by: SELF,
    }),
    created_at: "2026-11-06T11:00:00Z",
  }),
  approvalRequest({
    id: "90000000-0000-0000-0000-000000000003",
    title: "知识库文档审批：待扫描通知",
    status: "APPROVED",
    result: "approve",
    submitter_id: SUBMITTER_OTHER,
    document_version_id: "61000000-0000-0000-0000-000000000004",
    payload: approvalPayload({
      document_id: "60000000-0000-0000-0000-000000000004",
      document_title: "待扫描通知",
      version_id: "61000000-0000-0000-0000-000000000004",
      version_no: 1,
      source_filename: "待扫描通知.docx",
      created_by: SUBMITTER_OTHER,
    }),
    completed_at: "2026-11-06T12:00:00Z",
    created_at: "2026-11-06T11:30:00Z",
  }),
  approvalRequest({
    id: "90000000-0000-0000-0000-000000000004",
    title: "知识库文档审批：可疑附件",
    status: "REJECTED",
    result: "reject",
    reject_reason: "内容与学校口径不符，退回重写",
    submitter_id: SUBMITTER_OTHER,
    document_version_id: "61000000-0000-0000-0000-000000000002",
    payload: approvalPayload({
      document_id: "60000000-0000-0000-0000-000000000002",
      document_title: "可疑附件",
      version_id: "61000000-0000-0000-0000-000000000002",
      source_filename: "可疑附件.pdf",
    }),
    completed_at: "2026-11-06T13:00:00Z",
    created_at: "2026-11-06T12:30:00Z",
  }),
  approvalRequest({
    id: "90000000-0000-0000-0000-000000000005",
    title: "知识库文档审批：已撤销样例",
    status: "CANCELLED",
    result: "cancel",
    submitter_id: SELF,
    document_version_id: "61000000-0000-0000-0000-000000000005",
    payload: approvalPayload({
      document_title: "已撤销样例",
      version_id: "61000000-0000-0000-0000-000000000005",
      created_by: SELF,
    }),
    completed_at: "2026-11-06T14:00:00Z",
    created_at: "2026-11-06T13:30:00Z",
  }),
];

function clone(request: ApprovalRequestFixture): ApprovalRequestFixture {
  return { ...request, payload: request.payload ? { ...request.payload } : null };
}

function cloneConfig(config: ApprovalTypeConfigFixture): ApprovalTypeConfigFixture {
  return { ...config };
}

function json(route: Route, status: number, body: unknown): Promise<void> {
  return route.fulfill({
    status,
    contentType: "application/json",
    body: JSON.stringify(body),
  });
}

/** 与 kb-mock 同款 offset 游标（前端把 cursor 当不透明串）。 */
function paginate<T>(items: T[], url: URL): { items: T[]; next_cursor: string | null } {
  const limit = Number(url.searchParams.get("limit") ?? "20");
  const offset = Number(url.searchParams.get("cursor") ?? "0") || 0;
  const page = items.slice(offset, offset + limit);
  const nextCursor = offset + limit < items.length ? String(offset + limit) : null;
  return { items: page, next_cursor: nextCursor };
}

export async function mockApprovalsApi(
  page: Page,
  options: ApprovalMockOptions = {},
): Promise<ApprovalMock> {
  const requests = (options.requests ?? FIXTURE_APPROVAL_REQUESTS).map(clone);
  const documents = options.documents;
  const actions = new Map<string, ApprovalActionFixture[]>();
  const steps = new Map<string, ApprovalStepFixture[]>();
  const ccCandidates = (options.ccCandidates ?? FIXTURE_CC_CANDIDATES).map((item) => ({
    ...item,
  }));
  const ccRecipients = new Map<string, ApprovalCcRecipientFixture[]>();
  for (const [id, list] of Object.entries(options.ccRecipients ?? {})) {
    ccRecipients.set(
      id,
      list.map((item) => ({ ...item })),
    );
  }
  const typeConfigs = (options.typeConfigs ?? FIXTURE_APPROVAL_TYPES).map(cloneConfig);
  let actionSeq = 0;
  let ccSeq = 0;
  let ccReplaceFailed = false;
  let typeConfigSaveFailed = false;

  function candidateName(id: string): string | null {
    const fromCache = ccCandidates.find((item) => item.id === id);
    if (fromCache) return fromCache.display_name;
    for (const list of ccRecipients.values()) {
      const recipient = list.find((item) => item.user_id === id);
      if (recipient) return recipient.display_name;
    }
    return null;
  }

  function ccView(recipient: ApprovalCcRecipientFixture): ApprovalCcRecipientFixture {
    return {
      ...recipient,
      display_name: recipient.display_name ?? candidateName(recipient.user_id),
    };
  }

  function canEditCc(request: ApprovalRequestFixture): boolean {
    if (request.status !== "PENDING") return false;
    if (request.submitter_id === SELF) return true;
    if (request.type_code === "LEAVE") {
      const approver =
        steps.get(request.id)?.[0]?.approver_id ??
        (typeof request.payload?.["approver_id"] === "string"
          ? request.payload["approver_id"]
          : null);
      return approver === SELF;
    }
    return true;
  }

  function seedHistory(request: ApprovalRequestFixture): void {
    const history: ApprovalActionFixture[] = [
      {
        id: `a0000000-0000-0000-0000-${String(++actionSeq).padStart(12, "0")}`,
        actor_id: request.submitter_id,
        action: "submit",
        reason: null,
        created_at: request.created_at,
      },
    ];
    if (request.result === "approve") {
      history.push({
        id: `a0000000-0000-0000-0000-${String(++actionSeq).padStart(12, "0")}`,
        actor_id: SELF,
        action: "approve",
        reason: null,
        created_at: request.completed_at ?? request.created_at,
      });
    }
    if (request.result === "reject") {
      history.push({
        id: `a0000000-0000-0000-0000-${String(++actionSeq).padStart(12, "0")}`,
        actor_id: SELF,
        action: "reject",
        reason: request.reject_reason,
        created_at: request.completed_at ?? request.created_at,
      });
    }
    if (request.result === "cancel") {
      history.push({
        id: `a0000000-0000-0000-0000-${String(++actionSeq).padStart(12, "0")}`,
        actor_id: request.submitter_id,
        action: "cancel",
        reason: null,
        created_at: request.completed_at ?? request.created_at,
      });
    }
    actions.set(request.id, history);
    const approverId =
      typeof request.payload?.["approver_id"] === "string" ? request.payload["approver_id"] : null;
    const defaultSteps: ApprovalStepFixture[] = [
      {
        id: `s0000000-0000-0000-0000-${request.id.slice(-12)}`,
        step_no: 1,
        status: request.status,
        approver_id: approverId,
        acted_by: request.result ? (history[history.length - 1]?.actor_id ?? null) : null,
        acted_at: request.completed_at,
        comment: request.reject_reason,
        reminded_at: null,
        escalated_at: null,
      },
    ];
    const overrides = options.stepsById?.[request.id];
    steps.set(
      request.id,
      overrides
        ? overrides.map((override, index) => ({
            ...(defaultSteps[index] ?? {
              id: `s0000000-0000-0000-0000-${String(index + 1).padStart(12, "0")}`,
              step_no: index + 1,
              status: "PENDING",
              approver_id: null,
              acted_by: null,
              acted_at: null,
              comment: null,
              reminded_at: null,
              escalated_at: null,
            }),
            ...override,
          }))
        : defaultSteps,
    );
  }
  for (const request of requests) seedHistory(request);

  const captures: ApprovalMockCaptures = {
    listUrls: [],
    detailIds: [],
    decideCalls: [],
    cancelIds: [],
    submitCalls: [],
    buildCalls: [],
    candidateUrls: [],
    ccReplaceCalls: [],
    typeConfigGetCalls: 0,
    typeConfigUpdateCalls: [],
  };
  const jobs: ApprovalMock["state"]["jobs"] = [];
  let jobSeq = 0;
  let listRequests = 0;

  function byId(id: string): ApprovalRequestFixture | undefined {
    return requests.find((item) => item.id === id);
  }

  function appendAction(
    requestId: string,
    actorId: string,
    action: string,
    reason: string | null,
    now: string,
  ): void {
    const history = actions.get(requestId) ?? [];
    history.push({
      id: `a0000000-0000-0000-0000-${String(++actionSeq).padStart(12, "0")}`,
      actor_id: actorId,
      action,
      reason,
      created_at: now,
    });
    actions.set(requestId, history);
  }

  async function handleList(route: Route, kind: "todo" | "done" | "cc"): Promise<void> {
    captures.listUrls.push(route.request().url());
    listRequests += 1;
    if (options.listFailOnRequest === listRequests) {
      return json(route, 500, { detail: "服务暂时不可用" });
    }
    const url = new URL(route.request().url());
    let source =
      kind === "todo"
        ? requests.filter((item) => item.status === "PENDING")
        : kind === "done"
          ? requests.filter((item) =>
              (actions.get(item.id) ?? []).some((action) => action.actor_id === SELF),
            )
          : requests.filter((item) =>
              (ccRecipients.get(item.id) ?? []).some((item) => item.user_id === SELF),
            );
    const typeCode = url.searchParams.get("type_code");
    if (typeCode) source = source.filter((item) => item.type_code === typeCode);
    const status = url.searchParams.get("status");
    if (kind !== "todo" && status) source = source.filter((item) => item.status === status);
    return json(route, 200, paginate(source.map(clone), url));
  }

  async function handleDetail(route: Route, id: string): Promise<void> {
    captures.detailIds.push(id);
    if (options.detailMissingIds?.includes(id)) {
      return json(route, 404, { detail: { code: "APPROVAL_NOT_FOUND", message: "审批单不存在" } });
    }
    const request = byId(id);
    if (!request) {
      return json(route, 404, { detail: { code: "APPROVAL_NOT_FOUND", message: "审批单不存在" } });
    }
    return json(route, 200, {
      request: clone(request),
      steps: [...(steps.get(id) ?? [])],
      actions: [...(actions.get(id) ?? [])],
      cc_recipients: (ccRecipients.get(id) ?? []).map(ccView),
      can_edit_cc: canEditCc(request),
    });
  }

  async function handleCcCandidates(route: Route, id: string): Promise<void> {
    captures.candidateUrls.push(route.request().url());
    const request = byId(id);
    if (!request) {
      return json(route, 404, { detail: { code: "APPROVAL_NOT_FOUND", message: "审批单不存在" } });
    }
    if (request.status !== "PENDING") {
      return json(route, 409, {
        detail: {
          code: "APPROVAL_ALREADY_DECIDED",
          message: "该审批单已有最终结论",
          status: request.status,
          result: request.result,
        },
      });
    }
    if (!canEditCc(request)) {
      return json(route, 403, {
        detail: { code: "APPROVAL_CC_FORBIDDEN", message: "仅提交人或该类型审批人可设置抄送" },
      });
    }
    const url = new URL(route.request().url());
    const keyword = (url.searchParams.get("q") ?? "").trim().toLowerCase();
    const rawLimit = Number(url.searchParams.get("limit") ?? "20");
    const limit = Number.isInteger(rawLimit) && rawLimit > 0 ? Math.min(rawLimit, 50) : 20;
    const matched = ccCandidates.filter(
      (item) =>
        item.id !== request.submitter_id &&
        (!keyword || (item.display_name ?? "").toLowerCase().includes(keyword)),
    );
    return json(route, 200, {
      items: matched.slice(0, limit),
      has_more: matched.length > limit,
    });
  }

  async function handleReplaceCc(route: Route, id: string): Promise<void> {
    const body = (route.request().postDataJSON() as { user_ids?: unknown } | null) ?? {};
    captures.ccReplaceCalls.push({ id, body });
    const request = byId(id);
    if (!request) {
      return json(route, 404, { detail: { code: "APPROVAL_NOT_FOUND", message: "审批单不存在" } });
    }
    if (request.status !== "PENDING") {
      return json(route, 409, {
        detail: {
          code: "APPROVAL_ALREADY_DECIDED",
          message: "该审批单已有最终结论",
          status: request.status,
          result: request.result,
        },
      });
    }
    if (!canEditCc(request)) {
      return json(route, 403, {
        detail: { code: "APPROVAL_CC_FORBIDDEN", message: "仅提交人或该类型审批人可设置抄送" },
      });
    }
    if (options.ccReplaceFailure && !ccReplaceFailed) {
      ccReplaceFailed = true;
      const { status, ...detail } = options.ccReplaceFailure;
      return json(route, status, { detail });
    }
    if (!Array.isArray(body.user_ids)) {
      return json(route, 422, {
        detail: { code: "APPROVAL_CC_RECIPIENT_INVALID", message: "抄送人列表格式不正确" },
      });
    }
    const userIds = Array.from(
      new Set(body.user_ids.filter((item): item is string => typeof item === "string")),
    );
    if (userIds.length > 20) {
      return json(route, 422, {
        detail: { code: "APPROVAL_CC_LIMIT_EXCEEDED", message: "抄送人最多 20 人" },
      });
    }
    if (userIds.includes(request.submitter_id)) {
      return json(route, 422, {
        detail: { code: "APPROVAL_CC_RECIPIENT_INVALID", message: "不能把提交人加为抄送人" },
      });
    }
    const existing = new Map(
      (ccRecipients.get(id) ?? []).map((item) => [item.user_id, item] as const),
    );
    const now = new Date().toISOString();
    const recipients: ApprovalCcRecipientFixture[] = userIds.map((userId) => {
      const previous = existing.get(userId);
      if (previous) return previous;
      ccSeq += 1;
      return {
        id: `cc000000-0000-0000-0000-${String(ccSeq).padStart(12, "0")}`,
        user_id: userId,
        added_by: SELF,
        created_at: now,
        display_name: candidateName(userId),
      };
    });
    ccRecipients.set(id, recipients);
    return json(route, 200, { request_id: id, recipients: recipients.map(ccView) });
  }

  async function handleTypeConfigsGet(route: Route): Promise<void> {
    captures.typeConfigGetCalls += 1;
    return json(route, 200, typeConfigs.map(cloneConfig));
  }

  async function handleTypeConfigPut(route: Route, code: string): Promise<void> {
    const body = (route.request().postDataJSON() as Record<string, unknown> | null) ?? {};
    captures.typeConfigUpdateCalls.push({ code, body });
    if (options.typeConfigSaveFailure && !typeConfigSaveFailed) {
      typeConfigSaveFailed = true;
      const { status, ...detail } = options.typeConfigSaveFailure;
      return json(route, status, { detail });
    }
    const current = typeConfigs.find((item) => item.code === code);
    if (!current) {
      return json(route, 404, {
        detail: { code: "APPROVAL_TYPE_NOT_FOUND", message: "审批类型不存在" },
      });
    }
    current.remind_after_hours = Number(body.remind_after_hours);
    current.escalate_after_hours = Number(body.escalate_after_hours);
    return json(route, 200, cloneConfig(current));
  }

  async function handleDecide(
    route: Route,
    id: string,
    action: "approve" | "reject",
  ): Promise<void> {
    const body = (route.request().postDataJSON() as { reason?: string } | null) ?? {};
    captures.decideCalls.push({ id, action, body });
    const request = byId(id);
    // `service.py::decide_request`：404 → 状态机 → 自批 → 理由
    if (!request) {
      return json(route, 404, { detail: { code: "APPROVAL_NOT_FOUND", message: "审批单不存在" } });
    }
    if (request.status !== "PENDING") {
      return json(route, 409, {
        detail: {
          code: "APPROVAL_ALREADY_DECIDED",
          message: "该审批单已有最终结论",
          status: request.status,
          result: request.result,
        },
      });
    }
    const createdBy = request.payload?.["created_by"];
    if (request.submitter_id === SELF || createdBy === SELF) {
      return json(route, 403, {
        detail: {
          code: "SELF_APPROVAL_FORBIDDEN",
          message: "提交人或上传者不能审批该文档版本（无例外通道）",
        },
      });
    }
    const now = new Date().toISOString();
    if (action === "reject") {
      const reason = (body.reason ?? "").trim();
      if (!reason) {
        return json(route, 422, {
          detail: { code: "REJECT_REASON_REQUIRED", message: "驳回必须填写理由" },
        });
      }
      request.status = "REJECTED";
      request.result = "reject";
      request.reject_reason = reason;
      request.completed_at = now;
      appendAction(id, SELF, "reject", reason, now);
    } else {
      request.status = "APPROVED";
      request.result = "approve";
      request.completed_at = now;
      appendAction(id, SELF, "approve", null, now);
    }
    const step = (steps.get(id) ?? [])[0];
    if (step) {
      step.status = request.status;
      step.acted_by = SELF;
      step.acted_at = now;
      step.comment = request.reject_reason;
    }
    return json(route, 200, clone(request));
  }

  async function handleCancel(route: Route, id: string): Promise<void> {
    captures.cancelIds.push(id);
    const request = byId(id);
    // `service.py::cancel_request`：404 → 状态机 → 提交人
    if (!request) {
      return json(route, 404, { detail: { code: "APPROVAL_NOT_FOUND", message: "审批单不存在" } });
    }
    if (request.type_code !== "KB_DOCUMENT") {
      return json(route, 409, {
        detail: {
          code: "APPROVAL_TYPE_UNSUPPORTED",
          message: "该审批类型不支持在审批中心撤销",
        },
      });
    }
    if (request.status !== "PENDING") {
      return json(route, 409, {
        detail: {
          code: "APPROVAL_ALREADY_DECIDED",
          message: "该审批单已有最终结论，不能撤销",
          status: request.status,
          result: request.result,
        },
      });
    }
    if (request.submitter_id !== SELF) {
      return json(route, 403, {
        detail: { code: "APPROVAL_CANCEL_FORBIDDEN", message: "只有提交人可以撤销该审批单" },
      });
    }
    const now = new Date().toISOString();
    request.status = "CANCELLED";
    request.result = "cancel";
    request.completed_at = now;
    appendAction(id, SELF, "cancel", null, now);
    return json(route, 200, clone(request));
  }

  function findDocumentByVersion(versionId: string): KbDocumentFixture | undefined {
    return documents?.find((item) => item.current_version?.id === versionId);
  }

  async function handleSubmitKb(route: Route, versionId: string): Promise<void> {
    captures.submitCalls.push(versionId);
    const document = findDocumentByVersion(versionId);
    // `school_kb.py::submit_kb_document_version_approval`：404 → 可提交状态 → 唯一活跃单
    if (!document) {
      return json(route, 404, {
        detail: { code: "VERSION_NOT_FOUND", message: "文档版本不存在" },
      });
    }
    if (document.status !== "PENDING_APPROVAL") {
      return json(route, 409, {
        detail: { code: "KB_NOT_SUBMITTABLE", message: "该版本未通过扫描，不能提交审批" },
      });
    }
    if (
      requests.some((item) => item.document_version_id === versionId && item.status === "PENDING")
    ) {
      return json(route, 409, {
        detail: { code: "APPROVAL_ALREADY_PENDING", message: "该版本已有待审批的申请" },
      });
    }
    const now = new Date().toISOString();
    const version = document.current_version;
    const request = approvalRequest({
      id: `90000000-0000-0000-0000-${String(requests.length + 100).padStart(12, "0")}`,
      title: `知识库文档审批：${document.title}`,
      submitter_id: SELF,
      document_version_id: versionId,
      payload: approvalPayload({
        document_id: document.id,
        document_title: document.title,
        version_id: versionId,
        version_no: version?.version_no ?? 1,
        source_filename: version?.filename ?? "",
        created_by: SELF,
      }),
      created_at: now,
    });
    requests.unshift(request);
    seedHistory(request);
    return json(route, 201, {
      request_id: request.id,
      document_version_id: versionId,
      title: request.title,
      status: request.status,
      submitter_id: SELF,
      created_at: now,
    });
  }

  async function handleBuild(route: Route, versionId: string): Promise<void> {
    captures.buildCalls.push(versionId);
    const document = findDocumentByVersion(versionId);
    if (!document) {
      return json(route, 404, {
        detail: { code: "VERSION_NOT_FOUND", message: "文档版本不存在" },
      });
    }
    if (document.status !== "APPROVED") {
      return json(route, 409, {
        detail: { code: "KB_NOT_APPROVED", message: "该版本还未审批通过，不能创建构建" },
      });
    }
    if (jobs.some((job) => job.version_id === versionId)) {
      return json(route, 409, {
        detail: { code: "BUILD_ALREADY_ACTIVE", message: "该版本已有进行中的构建任务" },
      });
    }
    jobSeq += 1;
    const job = {
      job_id: `b0000000-0000-0000-0000-${String(jobSeq).padStart(12, "0")}`,
      version_id: versionId,
      status: "BUILD_QUEUED",
      attempt: 1,
    };
    jobs.push(job);
    return json(route, 201, {
      job_id: job.job_id,
      version_id: versionId,
      status: job.status,
      attempt: job.attempt,
      created_at: new Date().toISOString(),
    });
  }

  await page.route("**/api/v1/school/approvals/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();

    if (method === "GET" && path.endsWith("/school/approvals/todo")) {
      return handleList(route, "todo");
    }
    if (method === "GET" && path.endsWith("/school/approvals/done")) {
      return handleList(route, "done");
    }
    if (method === "GET" && path.endsWith("/school/approvals/cc")) {
      return handleList(route, "cc");
    }
    const candidateMatch = path.match(/\/school\/approvals\/([^/]+)\/cc-candidates$/);
    if (candidateMatch && method === "GET") {
      return handleCcCandidates(route, candidateMatch[1] ?? "");
    }
    const ccMatch = path.match(/\/school\/approvals\/([^/]+)\/cc$/);
    if (ccMatch && method === "PUT") {
      return handleReplaceCc(route, ccMatch[1] ?? "");
    }
    const match = path.match(/\/school\/approvals\/([^/]+)(\/approve|\/reject|\/cancel)?$/);
    if (match) {
      const id = match[1] ?? "";
      if (method === "GET") return handleDetail(route, id);
      if (method === "POST" && match[2] === "/approve") return handleDecide(route, id, "approve");
      if (method === "POST" && match[2] === "/reject") return handleDecide(route, id, "reject");
      if (method === "POST" && match[2] === "/cancel") return handleCancel(route, id);
    }
    return json(route, 404, { detail: "未 mock 的审批路径" });
  });

  await page.route("**/api/v1/school/approval-types**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();
    if (method === "GET" && path.endsWith("/school/approval-types")) {
      return handleTypeConfigsGet(route);
    }
    const match = path.match(/\/school\/approval-types\/([^/]+)$/);
    if (method === "PUT" && match) {
      return handleTypeConfigPut(route, decodeURIComponent(match[1] ?? ""));
    }
    return json(route, 404, { detail: "未 mock 的审批类型配置路径" });
  });

  await page.route("**/api/v1/school/kb/document-versions/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();
    if (method === "POST") {
      const submit = path.match(/\/school\/kb\/document-versions\/([^/]+)\/submit-approval$/);
      if (submit) return handleSubmitKb(route, submit[1] ?? "");
      const build = path.match(/\/school\/kb\/document-versions\/([^/]+)\/build$/);
      if (build) return handleBuild(route, build[1] ?? "");
    }
    return json(route, 404, { detail: "未 mock 的知识库版本路径" });
  });

  return {
    captures,
    state: {
      requests,
      actions,
      steps,
      ccRecipients,
      typeConfigs,
      jobs,
    },
  };
}
