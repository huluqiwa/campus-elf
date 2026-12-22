/** B 端账号删除/撤权管理页纯逻辑（M5-DEL-UI）：状态元数据、操作门禁、理由/顺延校验、错误文案与幂等键。 */

import { ApiError, toUserMessage } from "@campus-elf/api-client";

import { typeLabel } from "./account-logic";
import { codePointLength } from "./logic";

export const TERMINATION_REQUEST_CODE = "school.account_termination.request";
export const TERMINATION_FREEZE_CODE = "school.account_termination.freeze";
export const TERMINATION_APPEAL_CODE = "school.account_termination.appeal";

/** 管理页入口/读接口任一权限（与 AdminLayout/路由 meta.anyPermissions 同源）。 */
export const TERMINATION_VIEW_PERMISSIONS: readonly string[] = [
  TERMINATION_REQUEST_CODE,
  TERMINATION_FREEZE_CODE,
  TERMINATION_APPEAL_CODE,
];

export const TERMINATION_REASON_MAX = 500;
export const TERMINATION_EXTEND_DAYS_MAX = 30;
export const TERMINATION_CANDIDATE_QUERY_MAX = 50;
export const TERMINATION_PAGE_SIZE = 20;

export type TerminationTagType = "primary" | "success" | "info" | "warning" | "danger";

export interface TerminationStatusMeta {
  label: string;
  tone: TerminationTagType;
}

/** 10 档状态；未知状态显示原码并标注未知，不默认成安全态。 */
export const TERMINATION_STATUS_META: Record<string, TerminationStatusMeta> = {
  REQUESTED: { label: "已提交待处理", tone: "info" },
  PENDING_APPROVAL: { label: "待审批", tone: "warning" },
  PENDING_SAAS_REVIEW: { label: "等待平台复核", tone: "warning" },
  RETENTION_READONLY: { label: "保留期只读", tone: "warning" },
  APPEALED: { label: "申诉复核中", tone: "warning" },
  FROZEN: { label: "冻结中（人工复核）", tone: "danger" },
  REJECTED: { label: "已驳回", tone: "danger" },
  DELETED: { label: "已删除", tone: "danger" },
  ANONYMIZED: { label: "已匿名化", tone: "info" },
  CANCELLED: { label: "已撤销", tone: "info" },
};

export function terminationStatusMeta(status: string): TerminationStatusMeta {
  return TERMINATION_STATUS_META[status] ?? { label: `未知状态（${status}）`, tone: "warning" };
}

export function terminationStatusLabel(status: string): string {
  return terminationStatusMeta(status).label;
}

export const INITIATOR_TYPE_LABELS: Record<string, string> = {
  SELF: "本人申请",
  ADMIN: "管理员发起",
};

export function initiatorTypeLabel(initiatorType: string | null | undefined): string {
  const value = (initiatorType ?? "").trim();
  if (!value) return "—";
  return INITIATOR_TYPE_LABELS[value] ?? `未知方式（${value}）`;
}

export const TERMINATION_EVENT_LABELS: Record<string, string> = {
  submitted: "提交申请",
  approved: "审批通过",
  rejected: "驳回申请",
  appealed: "提交申诉",
  appeal_maintained: "维持保留期",
  appeal_revoked: "撤销删除并恢复账号",
  frozen: "冻结保留期",
  unfrozen: "解冻复核",
  anonymized: "到期匿名化",
  saas_approved: "平台复核通过",
  saas_rejected: "平台复核驳回",
};

/** 事件操作人：平台复核事件无租户 actor（actor_id 为空）时显示「平台复核」，其余空 actor 显示「系统」。 */
export function terminationEventActorLabel(
  eventType: string,
  actorId: string | null | undefined,
  actorDisplayName: string | null | undefined,
): string {
  const id = (actorId ?? "").trim();
  if (id) return terminationUserLabel(actorDisplayName, id);
  return eventType === "saas_approved" || eventType === "saas_rejected" ? "平台复核" : "系统";
}

export function terminationEventLabel(eventType: string): string {
  return TERMINATION_EVENT_LABELS[eventType] ?? `未知事件（${eventType}）`;
}

export function subjectUserTypeLabel(userType: string | null | undefined): string {
  const value = (userType ?? "").trim();
  if (!value) return "—";
  return typeLabel(value);
}

/** 显示名缺失/空白回退「用户 短ID」，不展示登录名或学号等敏感标识。 */
export function terminationUserLabel(
  displayName: string | null | undefined,
  userId: string | null | undefined,
): string {
  const name = (displayName ?? "").trim();
  if (name) return name;
  const id = (userId ?? "").trim();
  if (!id) return "用户 未知";
  const short = id.length > 8 ? id.slice(0, 8) : id;
  return `用户 ${short}`;
}

export function formatTerminationDateTime(iso: string | null | undefined): string {
  const value = (iso ?? "").trim();
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString("zh-CN", { hour12: false });
}

/** 管理读接口任一权限即可进入页面。 */
export function hasTerminationViewPermission(permissions: readonly string[]): boolean {
  return TERMINATION_VIEW_PERMISSIONS.some((code) => permissions.includes(code));
}

/** 保留期只读且持冻结权限时可冻结（倒计时暂停，转人工复核）。 */
export function canFreeze(status: string, permissions: readonly string[]): boolean {
  return status === "RETENTION_READONLY" && permissions.includes(TERMINATION_FREEZE_CODE);
}

/** 冻结中且持冻结权限时可解冻复核（恢复倒计时，可顺延保留期）。 */
export function canUnfreeze(status: string, permissions: readonly string[]): boolean {
  return status === "FROZEN" && permissions.includes(TERMINATION_FREEZE_CODE);
}

/** 申诉复核中且持申诉复核权限时可维持/撤销。 */
export function canReviewAppeal(status: string, permissions: readonly string[]): boolean {
  return status === "APPEALED" && permissions.includes(TERMINATION_APPEAL_CODE);
}

/** 待本校审批/待平台复核只提示去对应通道处理；管理页不另设通过/驳回入口。 */
export function awaitingApprovalHint(status: string): string | null {
  if (status === "PENDING_APPROVAL") return "等待审批中心处理，本页不提供通过/驳回";
  if (status === "PENDING_SAAS_REVIEW") return "等待平台复核，本校不提供通过/驳回";
  return null;
}

/** 理由校验（按 Unicode 码点）：必填 1–500 字；可选时仅 ≤500 字。返回错误文案或 null。 */
export function validateTerminationReason(
  reason: string,
  options: { required?: boolean } = {},
): string | null {
  const required = options.required ?? true;
  const value = (reason ?? "").trim();
  const length = codePointLength(value);
  if (required && length < 1) return "请填写理由";
  if (length > TERMINATION_REASON_MAX) {
    return `理由不能超过 ${TERMINATION_REASON_MAX} 个字`;
  }
  return null;
}

/** 解冻复核顺延天数：必须是 0–30 的整数。返回错误文案或 null。 */
export function extendDaysError(value: number | null | undefined): string | null {
  if (value === null || value === undefined || !Number.isInteger(value)) {
    return `顺延天数需为 0–${TERMINATION_EXTEND_DAYS_MAX} 的整数`;
  }
  if (value < 0 || value > TERMINATION_EXTEND_DAYS_MAX) {
    return `顺延天数需为 0–${TERMINATION_EXTEND_DAYS_MAX} 的整数`;
  }
  return null;
}

/** 候选搜索词按码点截到 50 字，与后端去空白后 ≤50 口径一致。 */
export function normalizeCandidateQuery(value: string): string {
  return Array.from((value ?? "").trim())
    .slice(0, TERMINATION_CANDIDATE_QUERY_MAX)
    .join("");
}

/** 每次打开弹窗生成一次；格式满足后端 `^[A-Za-z0-9._:-]{8,128}$`。 */
export function newTerminationIdempotencyKey(): string {
  const uuid =
    typeof globalThis.crypto?.randomUUID === "function"
      ? globalThis.crypto.randomUUID()
      : `${Date.now().toString(16)}-${Math.random().toString(16).slice(2)}-${Math.random()
          .toString(16)
          .slice(2)}`;
  return `term-${uuid}`;
}

export const TERMINATION_ERROR_FALLBACKS: Record<string, string> = {
  IDEMPOTENCY_KEY_REQUIRED: "缺少幂等键，请关闭弹窗后重试",
  IDEMPOTENCY_KEY_INVALID: "幂等键格式不正确，请关闭弹窗后重试",
  IDEMPOTENCY_KEY_REUSED: "本次提交内容已变化，请关闭弹窗后重新打开再提交",
  ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS: "该账号已有进行中的删除/撤权申请",
  ACCOUNT_TERMINATION_SELF_FORBIDDEN: "不能对自己发起删除/撤权申请",
  ACCOUNT_TERMINATION_SUBJECT_NOT_FOUND: "目标账号不存在或已不在本校",
  ACCOUNT_TERMINATION_SUBJECT_UNAVAILABLE: "目标账号当前不可用（仅启用中的账号可发起）",
  ACCOUNT_TERMINATION_REASON_INVALID: "理由必填且不能超过 500 个字",
  ACCOUNT_TERMINATION_DECISION_INVALID: "申诉复核决定不合法",
  ACCOUNT_TERMINATION_EXTEND_INVALID: "顺延天数需为 0–30 的整数",
  ACCOUNT_TERMINATION_NOT_FOUND: "申请不存在或已不可见",
  ACCOUNT_TERMINATION_NOT_FREEZABLE: "该申请当前不能冻结",
  ACCOUNT_TERMINATION_NOT_FROZEN: "该申请当前不在冻结状态",
  ACCOUNT_TERMINATION_NOT_APPEALED: "该申请当前没有待复核的申诉",
  ACCOUNT_TERMINATION_NOT_PENDING: "该申请当前不在待审批状态",
  ACCOUNT_TERMINATION_CONCURRENT_CONFLICT: "账号状态已被其他操作修改，请刷新后重试",
  ACCOUNT_TERMINATION_FILTER_INVALID: "筛选条件不合法",
  ACCOUNT_TERMINATION_CURSOR_INVALID: "分页游标已失效，请刷新重试",
  ACCOUNT_TERMINATION_CANDIDATE_QUERY_INVALID: "搜索词不能超过 50 个字",
  ACCOUNT_TERMINATION_CANDIDATE_LIMIT_INVALID: "候选数量需在 1–50 之间",
};

function errorDetail(error: unknown): Record<string, unknown> | null {
  let detail: unknown;
  if (error instanceof ApiError) {
    detail = error.detail;
  } else if (typeof error === "object" && error !== null && "detail" in error) {
    detail = (error as { detail?: unknown }).detail;
  } else {
    return null;
  }
  return typeof detail === "object" && detail !== null ? (detail as Record<string, unknown>) : null;
}

/** 服务端 message 优先；缺失时按错误码映射兜底；再兜底通用文案。 */
export function terminationErrorText(error: unknown, fallback: string): string {
  const detail = errorDetail(error);
  if (detail) {
    const message = detail.message;
    if (typeof message === "string" && message.trim()) return message.trim();
    const code = detail.code;
    if (typeof code === "string" && TERMINATION_ERROR_FALLBACKS[code]) {
      return TERMINATION_ERROR_FALLBACKS[code];
    }
  }
  return toUserMessage(error, fallback);
}
