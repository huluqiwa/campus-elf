/** 审批中心的纯逻辑（M3 KB-02B）：状态/动作文案、写控件门禁与理由预检，便于单元测试。
 *
 * 与后端同口径：全部判据（权限、状态机、自批）由已合并的
 * `app/api/school_approvals.py` / `app/approval/service.py` 裁决，这里只做
 * 「不给必然失败的按钮」的体验层预检（`account-logic.ts` 同一原则）。
 */

import { ApiError } from "@campus-elf/api-client";
import type { ApprovalListQuery, ApprovalRequestView } from "@campus-elf/api-client";

import { codePointLength } from "./logic";

/** 审批中心页面的入口码（`AdminLayout` 菜单与路由 `meta.permission` 同源）。 */
export const APPROVAL_TODO_CODE = "school.approval.todo";
/** 审批超时配置页入口/接口权限码。 */
export const APPROVAL_CONFIG_CODE = "school.approval.config";
/** 通过/驳回的权限码（后端 KB 审批类型）。 */
export const KB_APPROVAL_CODE = "school.kb.approval";
/** 请假审批类型的通过/驳回权限码（后端 LEAVE 类型）。 */
export const LEAVE_APPROVAL_CODE = "school.approval.leave";
/** 账号删除/撤权审批类型的通过/驳回权限码（后端 ACCOUNT_TERMINATION 类型）。 */
export const ACCOUNT_TERMINATION_APPROVAL_CODE = "school.approval.account_termination";
/** 提交审批与撤销自助路径的权限码（后端 `UploaderDep`）。 */
export const KB_UPLOAD_CODE = "school.kb.upload";
/** 创建构建的权限码（后端 `BuilderDep`）。 */
export const KB_BUILD_CODE = "school.kb.build";

/** 驳回理由长度上限，与后端 `KbApprovalDecidePayload` 的 `max_length=500` 同界。 */
export const APPROVAL_REASON_MAX_LENGTH = 500;
/** 超时阈值边界（与后端 `MIN_TIMEOUT_HOURS` / `MAX_TIMEOUT_HOURS` 同界）。 */
export const TIMEOUT_MIN_HOURS = 1;
export const TIMEOUT_MAX_HOURS = 720;
/** 配置修改理由上限（与后端 `CONFIG_REASON_MAX_LENGTH` 同界）。 */
export const CONFIG_REASON_MAX_LENGTH = 200;

/** 本页能决定与展示的审批类型（与后端动态分发同口径）。 */
export const SUPPORTED_TYPE_CODES: readonly string[] = [
  "KB_DOCUMENT",
  "LEAVE",
  "ACCOUNT_TERMINATION",
];

/** 类型 → 通过/驳回所需权限码。 */
const DECIDE_PERMISSION_BY_TYPE: Record<string, string> = {
  KB_DOCUMENT: KB_APPROVAL_CODE,
  LEAVE: LEAVE_APPROVAL_CODE,
  ACCOUNT_TERMINATION: ACCOUNT_TERMINATION_APPROVAL_CODE,
};

export interface ApprovalStatusMeta {
  label: string;
  tone: "success" | "warning" | "danger" | "info";
}

/** 审批单状态四档；未知档位显示原码，不默认成安全态（`account-logic.statusLabel` 同口径）。 */
const REQUEST_STATUS_META: Record<string, ApprovalStatusMeta> = {
  PENDING: { label: "待审批", tone: "warning" },
  APPROVED: { label: "已通过", tone: "success" },
  REJECTED: { label: "已驳回", tone: "danger" },
  CANCELLED: { label: "已撤销", tone: "info" },
};

export function approvalStatusMeta(status: string): ApprovalStatusMeta {
  return REQUEST_STATUS_META[status] ?? { label: `未知状态（${status}）`, tone: "warning" };
}

/** 动作留痕的文案（`actions[].action`；未知档位显示原码）。 */
const ACTION_LABELS: Record<string, string> = {
  submit: "提交",
  approve: "通过",
  reject: "驳回",
  cancel: "撤销",
};

export function actionLabel(action: string): string {
  return ACTION_LABELS[action] ?? `未知动作（${action}）`;
}

/** 审批类型文案；未知档位显示原码。 */
const TYPE_LABELS: Record<string, string> = {
  KB_DOCUMENT: "知识库文档",
  LEAVE: "请假申请",
  ACCOUNT_TERMINATION: "账号删除/撤权",
};

export function approvalTypeLabel(typeCode: string): string {
  return TYPE_LABELS[typeCode] ?? `未知类型（${typeCode}）`;
}

export type ApprovalTabKey = "todo" | "done" | "cc";

export interface ApprovalFilterOption {
  value: string;
  label: string;
}

/** 类型筛选选项：空串 = 全部。 */
export const APPROVAL_TYPE_FILTER_OPTIONS: readonly ApprovalFilterOption[] = [
  { value: "", label: "全部类型" },
  { value: "KB_DOCUMENT", label: "知识库文档" },
  { value: "LEAVE", label: "请假申请" },
  { value: "ACCOUNT_TERMINATION", label: "账号删除/撤权" },
];

/** 状态筛选选项：仅已办/抄送可用的三个终态（待办恒为 PENDING，后端传 status 会 422）。 */
export const APPROVAL_STATUS_FILTER_OPTIONS: readonly ApprovalFilterOption[] = [
  { value: "", label: "全部状态" },
  { value: "APPROVED", label: "已通过" },
  { value: "REJECTED", label: "已驳回" },
  { value: "CANCELLED", label: "已撤销" },
];

/** 生成列表查询参数：过滤空串；待办页签不透传 status。 */
export function approvalListQuery(
  tab: ApprovalTabKey,
  filters: { typeCode?: string; status?: string },
  limit: number,
  cursor?: string | null,
): ApprovalListQuery {
  const query: ApprovalListQuery = { limit };
  if (cursor) query.cursor = cursor;
  const typeCode = filters.typeCode?.trim();
  if (typeCode) query.type_code = typeCode;
  const status = tab === "todo" ? "" : filters.status?.trim();
  if (status) query.status = status;
  return query;
}

/** 展示名回退：后端 display_name 可空（孤儿/匿名化账号），用短 ID 兜底。 */
export function shortUserId(userId: string): string {
  return userId.length > 6 ? userId.slice(-6) : userId;
}

export function userDisplayName(displayName: string | null | undefined, userId: string): string {
  const trimmed = displayName?.trim();
  return trimmed ? trimmed : `用户 ${shortUserId(userId)}`;
}

export interface TimeoutConfigInput {
  remind_after_hours: number | null | undefined;
  escalate_after_hours: number | null | undefined;
  reason: string;
}

export interface TimeoutConfigErrors {
  remind_after_hours?: string;
  escalate_after_hours?: string;
  reason?: string;
}

function timeoutHoursError(value: number | null | undefined): string | null {
  if (value === null || value === undefined || !Number.isInteger(value)) {
    return "请输入 1–720 的整数小时";
  }
  if (value < TIMEOUT_MIN_HOURS || value > TIMEOUT_MAX_HOURS) {
    return `小时数需在 ${TIMEOUT_MIN_HOURS}–${TIMEOUT_MAX_HOURS} 之间`;
  }
  return null;
}

/** 超时配置表单校验：返回字段级错误；空对象表示通过。 */
export function approvalTimeoutConfigErrors(input: TimeoutConfigInput): TimeoutConfigErrors {
  const errors: TimeoutConfigErrors = {};
  const remindError = timeoutHoursError(input.remind_after_hours);
  if (remindError) errors.remind_after_hours = remindError;
  const escalateError = timeoutHoursError(input.escalate_after_hours);
  if (escalateError) errors.escalate_after_hours = escalateError;
  if (
    !remindError &&
    !escalateError &&
    (input.escalate_after_hours as number) <= (input.remind_after_hours as number)
  ) {
    errors.escalate_after_hours = "升级时间必须晚于提醒时间";
  }
  const reason = input.reason.trim();
  if (!reason) {
    errors.reason = "请填写修改理由";
  } else if (codePointLength(reason) > CONFIG_REASON_MAX_LENGTH) {
    errors.reason = `修改理由不能超过 ${CONFIG_REASON_MAX_LENGTH} 个字`;
  }
  return errors;
}

/** 超时配置保存错误：服务端 message 为主，错误码/状态码兜底。 */
export function approvalConfigErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof ApiError) {
    const detail = error.detail;
    if (typeof detail === "string" && detail.trim()) return detail;
    if (detail && typeof detail === "object" && !Array.isArray(detail)) {
      const message = (detail as { message?: unknown }).message;
      if (typeof message === "string" && message.trim()) return message;
    }
    const code = approvalErrorCode(error);
    if (code === "APPROVAL_TIMEOUT_CONFIG_INVALID") {
      return "提醒/升级小时数不合法：需为 1–720 的整数，且升级时间必须晚于提醒时间";
    }
    if (code === "APPROVAL_CONFIG_REASON_INVALID") {
      return "修改理由必填，且不能超过 200 个字";
    }
    if (error.status === 403) return "缺少「审批超时配置」权限，无法修改";
    if (error.message && !/^请求失败（\d+）$/.test(error.message)) return error.message;
  }
  return fallback;
}

/**
 * 驳回理由预检：后端判据是「strip 后非空」（422 `REJECT_REASON_REQUIRED`）+
 * ≤500 字（`REASON_TOO_LONG`）；按码点计数与后端 `len()` 同口径（TD-259 教训）。
 */
export function approvalReasonError(reason: string): string | null {
  const value = reason.trim();
  if (!value) return "驳回必须填写理由";
  const length = codePointLength(value);
  if (length > APPROVAL_REASON_MAX_LENGTH) {
    return `驳回理由不能超过 ${APPROVAL_REASON_MAX_LENGTH} 个字`;
  }
  return null;
}

export interface ApprovalGate {
  allowed: boolean;
  /** `allowed=false` 时给人看的一句话；`allowed=true` 时为 null。 */
  hint: string | null;
}

function allow(): ApprovalGate {
  return { allowed: true, hint: null };
}

function deny(hint: string): ApprovalGate {
  return { allowed: false, hint };
}

function missingPermissionHint(code: string): string {
  const labels: Record<string, string> = {
    [KB_APPROVAL_CODE]: "知识库审批",
    [KB_UPLOAD_CODE]: "知识库上传",
    [LEAVE_APPROVAL_CODE]: "请假审批",
    [ACCOUNT_TERMINATION_APPROVAL_CODE]: "账号删除/撤权审批",
  };
  const label = labels[code];
  return label ? `缺少「${label}」权限，这一项用不了` : "缺少相应权限，这一项用不了";
}

/**
 * 通过/驳回按钮的门禁：类型受支持 + 对应类型审批权限 + 仍是 PENDING。
 * **不做自批预判**——前端不猜服务端提交人/审批人归属，403 由后端裁决并 toast。
 */
export function decideGate(
  request: ApprovalRequestView,
  permissions: readonly string[],
): ApprovalGate {
  const permission = DECIDE_PERMISSION_BY_TYPE[request.type_code];
  if (!permission) {
    return deny(`「${approvalTypeLabel(request.type_code)}」类型暂不支持在本页审批`);
  }
  if (!permissions.includes(permission)) return deny(missingPermissionHint(permission));
  if (request.status !== "PENDING") {
    return deny(`该审批单已有最终结论（${approvalStatusMeta(request.status).label}）`);
  }
  return allow();
}

/**
 * 撤销按钮的门禁：仅 KB 文档单可走审批中心撤销；本页门禁同时要求
 * `school.kb.upload` + 仍是 PENDING + 是自己提交的。
 */
export function cancelGate(
  request: ApprovalRequestView,
  selfUserId: string | null,
  permissions: readonly string[],
): ApprovalGate {
  if (request.type_code === "LEAVE") {
    return deny("请假申请由学生在 C 端撤回，审批中心不支持撤销");
  }
  if (request.type_code !== "KB_DOCUMENT") {
    return deny("该审批类型不支持在审批中心撤销");
  }
  if (!permissions.includes(KB_UPLOAD_CODE)) return deny(missingPermissionHint(KB_UPLOAD_CODE));
  if (request.status !== "PENDING") {
    return deny(`该审批单已有最终结论（${approvalStatusMeta(request.status).label}），不能撤销`);
  }
  if (selfUserId === null || request.submitter_id !== selfUserId) {
    return deny("只有提交人可以撤销该审批单");
  }
  return allow();
}

/** 请假单在审批快照 `payload` 里的展示字段（提交时由后端写入）。 */
export interface LeaveSnapshot {
  studentName: string | null;
  studentNo: string | null;
  className: string | null;
  startDate: string | null;
  endDate: string | null;
  days: number | null;
  reason: string | null;
  approverId: string | null;
}

function payloadText(payload: Record<string, unknown>, key: string): string | null {
  const value = payload[key];
  return typeof value === "string" && value ? value : null;
}

export function leaveSnapshot(
  payload: Record<string, unknown> | null | undefined,
): LeaveSnapshot | null {
  if (!payload) return null;
  const days = payload.days;
  return {
    studentName: payloadText(payload, "student_name"),
    studentNo: payloadText(payload, "student_no"),
    className: payloadText(payload, "class_name"),
    startDate: payloadText(payload, "start_date"),
    endDate: payloadText(payload, "end_date"),
    days: typeof days === "number" ? days : null,
    reason: payloadText(payload, "reason"),
    approverId: payloadText(payload, "approver_id"),
  };
}

/** 账号删除/撤权审批快照里的展示字段（提交时由后端写入，D4-A 仅对持审批权限者下发）。 */
export interface TerminationSnapshot {
  subjectName: string | null;
  subjectUserId: string | null;
  initiatorType: string | null;
  reason: string | null;
}

export function terminationSnapshot(
  payload: Record<string, unknown> | null | undefined,
): TerminationSnapshot | null {
  if (!payload) return null;
  return {
    subjectName: payloadText(payload, "subject_display_name"),
    subjectUserId: payloadText(payload, "subject_user_id"),
    initiatorType: payloadText(payload, "initiator_type"),
    reason: payloadText(payload, "reason"),
  };
}

export function approveConfirmText(request: ApprovalRequestView): string {
  if (request.type_code === "LEAVE") {
    return `确认通过「${request.title}」？通过后该请假申请生效，且不能再撤销本审批。`;
  }
  if (request.type_code === "ACCOUNT_TERMINATION") {
    return `确认通过「${request.title}」？通过后该账号将被强制退出并进入 5 天只读保留期，到期后删除/匿名化，且不能再撤销本审批。`;
  }
  return `确认通过「${request.title}」？通过后该版本即可创建构建任务，且不能再撤销本审批。`;
}

export function approveSuccessText(request: ApprovalRequestView): string {
  if (request.type_code === "LEAVE") return "已通过该请假申请";
  if (request.type_code === "ACCOUNT_TERMINATION") {
    return "已通过该账号删除/撤权申请，账号已进入保留期只读";
  }
  return "已通过该审批单";
}

export function rejectSuccessText(request: ApprovalRequestView): string {
  if (request.type_code === "LEAVE") {
    return "已驳回该请假申请，学生可在请假详情查看理由";
  }
  if (request.type_code === "ACCOUNT_TERMINATION") {
    return "已驳回该账号删除/撤权申请，申请人可在进度中查看结果";
  }
  return "已驳回该审批单，提交人会在已办列表看到理由";
}

/** 从 ApiError detail 里取机器可读码（`rbac-logic.rbacErrorCode` 同型）。 */
export function approvalErrorCode(error: unknown): string | null {
  if (!(error instanceof ApiError)) return null;
  const detail = error.detail;
  if (!detail || typeof detail !== "object") return null;
  const { code } = detail as { code?: unknown };
  return typeof code === "string" ? code : null;
}

/** 提交审批 / 创建构建的 409 人话文案（服务端 message 是主文案，码是兜底）。 */
export function kbEntryConflictMessage(error: unknown, fallback: string): string {
  const code = approvalErrorCode(error);
  if (code === "APPROVAL_ALREADY_PENDING") return "该版本已有待审批的申请，无需重复提交";
  if (code === "BUILD_ALREADY_ACTIVE") return "该版本已有进行中的构建任务";
  if (code === "KB_NOT_SUBMITTABLE") return "该版本未通过扫描，不能提交审批";
  if (code === "KB_NOT_APPROVED") return "该版本还未审批通过，不能创建构建";
  return fallback;
}

/** REJECTED 文档抽屉的静态指引（TD-291：文档维度直显驳回理由挂 KB-03 的只读端点）。 */
export const REJECT_REASON_GUIDANCE = "该版本已驳回：理由与审批记录请到「审批中心 → 已办」查看";
