/** C 端账号删除与保留期页纯逻辑（M5-DEL-UI）：权限、状态说明、可申诉判断、理由校验与错误文案。 */

import type { MyTerminationView } from "@campus-elf/api-client";

export const CAMPUS_TERMINATION_REQUEST_CODE = "campus.account_termination.request";
export const CAMPUS_TERMINATION_APPEAL_CODE = "campus.account_termination.appeal";
export const CAMPUS_TERMINATION_PERMISSIONS: readonly string[] = [
  CAMPUS_TERMINATION_REQUEST_CODE,
  CAMPUS_TERMINATION_APPEAL_CODE,
];
export const TERMINATION_REASON_MAX = 500;

const ACTIVE_STATUSES = new Set([
  "REQUESTED",
  "PENDING_APPROVAL",
  "PENDING_SAAS_REVIEW",
  "RETENTION_READONLY",
  "APPEALED",
  "FROZEN",
]);

export type CampusTerminationTone = "primary" | "success" | "warning" | "danger" | "default";

export interface CampusTerminationStatusMeta {
  label: string;
  tone: CampusTerminationTone;
}

export const CAMPUS_TERMINATION_STATUS_META: Record<string, CampusTerminationStatusMeta> = {
  REQUESTED: { label: "已提交待处理", tone: "primary" },
  PENDING_APPROVAL: { label: "等待学校审批", tone: "warning" },
  PENDING_SAAS_REVIEW: { label: "等待平台复核", tone: "warning" },
  RETENTION_READONLY: { label: "保留期只读", tone: "warning" },
  APPEALED: { label: "申诉处理中", tone: "warning" },
  FROZEN: { label: "已冻结（人工复核）", tone: "danger" },
  REJECTED: { label: "已驳回", tone: "danger" },
  DELETED: { label: "已删除", tone: "default" },
  ANONYMIZED: { label: "已匿名化", tone: "default" },
  CANCELLED: { label: "已撤销", tone: "default" },
};

export function campusTerminationStatusMeta(status: string): CampusTerminationStatusMeta {
  return (
    CAMPUS_TERMINATION_STATUS_META[status] ?? {
      label: `未知状态（${status}）`,
      tone: "warning",
    }
  );
}

export const CAMPUS_TERMINATION_EVENT_LABELS: Record<string, string> = {
  submitted: "提交申请",
  approved: "申请通过",
  rejected: "申请被驳回",
  appealed: "提交申诉",
  appeal_maintained: "维持删除决定",
  appeal_revoked: "申诉通过，已恢复账号",
  frozen: "保留期被冻结",
  unfrozen: "保留期解冻",
  anonymized: "到期匿名化",
  saas_approved: "平台复核通过",
  saas_rejected: "平台复核驳回",
};

export function campusTerminationEventLabel(eventType: string): string {
  return CAMPUS_TERMINATION_EVENT_LABELS[eventType] ?? `未知事件（${eventType}）`;
}

export function campusTerminationInitiatorLabel(initiatorType: string | null | undefined): string {
  const value = (initiatorType ?? "").trim();
  if (!value) return "—";
  if (value === "SELF") return "本人申请";
  if (value === "ADMIN") return "管理员发起";
  return `未知方式（${value}）`;
}

export function formatCampusTerminationDateTime(iso: string | null | undefined): string {
  const value = (iso ?? "").trim();
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString("zh-CN", { hour12: false });
}

export function hasCampusTerminationAccess(permissions: readonly string[]): boolean {
  return CAMPUS_TERMINATION_PERMISSIONS.some((code) => permissions.includes(code));
}

export function hasCampusTerminationRequestPermission(permissions: readonly string[]): boolean {
  return permissions.includes(CAMPUS_TERMINATION_REQUEST_CODE);
}

export function hasCampusTerminationAppealPermission(permissions: readonly string[]): boolean {
  return permissions.includes(CAMPUS_TERMINATION_APPEAL_CODE);
}

export interface CampusTerminationGate {
  allowed: boolean;
  hint: string | null;
}

export function isActiveTermination(item: Pick<MyTerminationView, "status">): boolean {
  return ACTIVE_STATUSES.has(item.status);
}

export function activeTermination(items: readonly MyTerminationView[]): MyTerminationView | null {
  return items.find((item) => isActiveTermination(item)) ?? null;
}

/** 自助删除提交门禁：有提交权限且当前没有进行中的申请才放行。 */
export function submitSelfGate(
  items: readonly MyTerminationView[],
  permissions: readonly string[],
): CampusTerminationGate {
  if (!hasCampusTerminationRequestPermission(permissions)) {
    return { allowed: false, hint: "当前账号无提交申请权限" };
  }
  if (activeTermination(items)) {
    return { allowed: false, hint: "你已有进行中的申请，请在下方查看进度" };
  }
  return { allowed: true, hint: null };
}

/** 只有处于保留期只读（未申诉）且持申诉权限时才能申诉；一条申请一生仅此窗口。 */
export function appealableTermination(
  items: readonly MyTerminationView[],
  permissions: readonly string[],
): MyTerminationView | null {
  if (!hasCampusTerminationAppealPermission(permissions)) return null;
  return items.find((item) => item.status === "RETENTION_READONLY") ?? null;
}

/** 结果说明：区分「被驳回」与「申诉复核撤销」（后者事件为 appeal_revoked，reject_reason 为空）。 */
export function campusTerminationOutcomeText(
  item: Pick<MyTerminationView, "status" | "reject_reason" | "events">,
): string | null {
  if (item.status === "REJECTED") {
    if (item.events.some((event) => event.event_type === "appeal_revoked")) {
      return "申诉复核通过：已撤销删除，账号已恢复启用";
    }
    const reason = (item.reject_reason ?? "").trim();
    return reason ? `申请被驳回：${reason}` : "申请已驳回";
  }
  if (item.status === "PENDING_APPROVAL") return "等待学校审批，审批通过后将进入 5 天只读保留期";
  if (item.status === "PENDING_SAAS_REVIEW") {
    return "等待平台复核，平台通过后将进入 5 天只读保留期";
  }
  if (item.status === "RETENTION_READONLY") return "保留期只读中，到期前可提交申诉";
  if (item.status === "APPEALED") return "申诉已提交，等待学校复核";
  if (item.status === "FROZEN") return "保留期已冻结，等待人工复核";
  if (item.status === "DELETED") return "账号已删除";
  if (item.status === "ANONYMIZED") return "保留期已结束，账号数据已匿名化";
  return null;
}

/** 自助提交理由可空，但去空白后 ≤500 字。返回错误文案或 null。 */
export function validateSelfTerminationReason(reason: string): string | null {
  const length = Array.from((reason ?? "").trim()).length;
  return length > TERMINATION_REASON_MAX ? `理由不能超过 ${TERMINATION_REASON_MAX} 个字` : null;
}

/** 申诉理由必填 1–500 字。返回错误文案或 null。 */
export function validateAppealReason(reason: string): string | null {
  const value = (reason ?? "").trim();
  const length = Array.from(value).length;
  if (length < 1) return "请填写申诉理由";
  if (length > TERMINATION_REASON_MAX) return `申诉理由不能超过 ${TERMINATION_REASON_MAX} 个字`;
  return null;
}

export function newCampusTerminationIdempotencyKey(): string {
  const uuid =
    typeof globalThis.crypto?.randomUUID === "function"
      ? globalThis.crypto.randomUUID()
      : `${Date.now().toString(16)}-${Math.random().toString(16).slice(2)}-${Math.random()
          .toString(16)
          .slice(2)}`;
  return `cterm-${uuid}`;
}

const ERROR_FALLBACKS: Record<string, string> = {
  IDEMPOTENCY_KEY_REQUIRED: "缺少提交凭证，请关闭窗口后重试",
  IDEMPOTENCY_KEY_INVALID: "提交凭证无效，请关闭窗口后重试",
  IDEMPOTENCY_KEY_REUSED: "提交内容已变化，请关闭窗口后重新提交",
  ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS: "你已有进行中的账号删除/撤权申请",
  ACCOUNT_TERMINATION_REASON_INVALID: "理由不能超过 500 个字",
  ACCOUNT_TERMINATION_NOT_APPEALABLE: "当前没有可申诉的保留期申请",
  ACCOUNT_TERMINATION_NOT_FOUND: "申请记录不存在或已不可见",
  ACCOUNT_TERMINATION_CURSOR_INVALID: "列表已更新，请刷新重试",
};

/** 后端 `{code, message}` 优先，按码兜底，再退回通用文案；不显示英文网络异常。 */
export function campusTerminationErrorText(error: unknown, fallback: string): string {
  let detail: unknown;
  if (typeof error === "object" && error !== null && "detail" in error) {
    detail = (error as { detail?: unknown }).detail;
  }
  if (typeof detail === "object" && detail !== null) {
    const message = (detail as { message?: unknown }).message;
    if (typeof message === "string" && message.trim()) return message.trim();
    const code = (detail as { code?: unknown }).code;
    if (typeof code === "string" && ERROR_FALLBACKS[code]) return ERROR_FALLBACKS[code];
  }
  if (error instanceof Error && error.message) {
    const technical = /failed to fetch|networkerror|load failed|aborted/i.test(error.message);
    if (!technical) return error.message;
  }
  return fallback;
}
