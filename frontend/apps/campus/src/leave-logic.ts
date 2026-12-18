/** C 端请假纯逻辑（M5-LEAVE-04）：状态/角色/审批人文案、天数计算、表单校验与错误归一。
 *
 * 校验口径与后端 `app/leave/service.py::_validate_complete` 对齐（仅改善体验，后端仍是唯一门禁）。
 */

import { toUserMessage, type LeaveApproverOption, type LeaveView } from "@campus-elf/api-client";

export const LEAVE_REASON_MIN = 50;
export const LEAVE_REASON_MAX = 1000;
export const LEAVE_DAYS_MAX = 366;

export const LEAVE_STATUS_LABELS: Record<string, string> = {
  DRAFT: "草稿",
  PENDING: "待审批",
  APPROVED: "已通过",
  REJECTED: "已驳回",
  WITHDRAWN: "已撤回",
};

export const LEAVE_BLOCKER_MESSAGES: Record<string, string> = {
  LEAVE_STUDENT_PROFILE_INCOMPLETE: "学生档案缺少姓名或学号，请联系老师完善后再提交请假",
  LEAVE_CLASS_NOT_ASSIGNED: "尚未分配班级，请联系老师分配班级后再提交请假",
  LEAVE_APPROVER_UNAVAILABLE: "本班暂无可选审批人（班主任/辅导员），请联系老师配置",
};

export function leaveStatusLabel(status: string): string {
  return LEAVE_STATUS_LABELS[status] ?? status;
}

function trimmed(value: string | null | undefined): string {
  return (value ?? "").trim();
}

/** 审批人选项显示文案：优先姓名；空白时按角色兜底（不显示登录名/邮箱）。 */
export function approverOptionLabel(
  option: Pick<LeaveApproverOption, "displayName" | "roles">,
): string {
  const name = trimmed(option.displayName);
  if (name) return name;
  const roles = option.roles
    .map((role) => (role === "HEAD_TEACHER" ? "班主任" : role === "COUNSELOR" ? "辅导员" : ""))
    .filter((item) => item.length > 0);
  return roles.length > 0 ? roles.join("、") : "审批人";
}

/** 详情/列表里的审批人文案：能从当前上下文匹配到显示姓名，否则显示审批人 ID 尾号。 */
export function approverDisplayLabel(
  approverId: string | null,
  approvers: LeaveApproverOption[],
): string {
  if (!approverId) return "未选择";
  const matched = approvers.find((item) => item.id === approverId);
  if (matched) return approverOptionLabel(matched);
  const tail = approverId.slice(-4);
  return `审批人尾号 ${tail}`;
}

/** 含首尾天数：YYYY-MM-DD → 1..366；空/非法/结束早于开始返回 null。 */
export function computeLeaveDays(startDate: string, endDate: string): number | null {
  const start = parseIsoDate(startDate);
  const end = parseIsoDate(endDate);
  if (start === null || end === null || end < start) return null;
  const days = Math.round((end - start) / 86_400_000) + 1;
  return days >= 1 && days <= LEAVE_DAYS_MAX ? days : null;
}

function parseIsoDate(value: string): number | null {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (!match) return null;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const utc = Date.UTC(year, month - 1, day);
  const date = new Date(utc);
  if (
    date.getUTCFullYear() !== year ||
    date.getUTCMonth() !== month - 1 ||
    date.getUTCDate() !== day
  ) {
    return null;
  }
  return utc;
}

export interface LeaveFormInput {
  approverId: string | null;
  reason: string;
  startDate: string;
  endDate: string;
}

export type LeaveFormValidation =
  | { ok: true; days: number; reason: string }
  | {
      ok: false;
      message: string;
      field: "reason" | "start_date" | "end_date" | "days" | "approver_id";
    };

export function leaveReasonLength(value: string): number {
  // 与后端 Python len() 同口径：按 Unicode 码点计数（emoji 等代理对算 1 字）。
  return Array.from(value).length;
}

/** 提交前校验（顺序与后端 `_validate_complete` 一致）。 */
export function validateLeaveForm(input: LeaveFormInput): LeaveFormValidation {
  const reason = input.reason.trim();
  const reasonLength = leaveReasonLength(reason);
  if (reasonLength < LEAVE_REASON_MIN) {
    return {
      ok: false,
      field: "reason",
      message: `请假缘由不少于 ${LEAVE_REASON_MIN} 字（当前 ${reasonLength} 字）`,
    };
  }
  if (reasonLength > LEAVE_REASON_MAX) {
    return { ok: false, field: "reason", message: `请假缘由不能超过 ${LEAVE_REASON_MAX} 字` };
  }
  if (!input.startDate) {
    return { ok: false, field: "start_date", message: "请填写开始日期" };
  }
  if (!input.endDate) {
    return { ok: false, field: "end_date", message: "请填写结束日期" };
  }
  const startMs = parseIsoDate(input.startDate);
  if (startMs === null) {
    return { ok: false, field: "start_date", message: "开始日期格式不正确" };
  }
  const endMs = parseIsoDate(input.endDate);
  if (endMs === null) {
    return { ok: false, field: "end_date", message: "结束日期格式不正确" };
  }
  if (input.endDate < input.startDate) {
    return { ok: false, field: "end_date", message: "结束日期不能早于开始日期" };
  }
  const days = Math.round((endMs - startMs) / 86_400_000) + 1;
  if (days < 1 || days > LEAVE_DAYS_MAX) {
    return {
      ok: false,
      field: "days",
      message: `请假天数必须在 1 到 ${LEAVE_DAYS_MAX} 之间`,
    };
  }
  if (!input.approverId) {
    return { ok: false, field: "approver_id", message: "请选择班主任或辅导员作为审批人" };
  }
  return { ok: true, days, reason };
}

/** 表单上下文阻塞码 → 可读提示；空列表返回 null。 */
export function leaveBlockersText(blockers: string[]): string | null {
  if (blockers.length === 0) return null;
  const messages = blockers.map(
    (code) => LEAVE_BLOCKER_MESSAGES[code] ?? "当前无法提交请假，请联系老师完善信息",
  );
  return Array.from(new Set(messages)).join("；");
}

/** 生成合法幂等键（后端 `^[A-Za-z0-9._:-]{8,128}$`）。 */
export function newLeaveIdempotencyKey(kind: "create" | "submit"): string {
  return `leave-${kind}-${crypto.randomUUID()}`;
}

/** 后端错误信封（detail.message/detail）→ 用户可读文案。 */
export function leaveErrorText(error: unknown, fallback: string): string {
  if (typeof error === "object" && error !== null && "detail" in error) {
    const detail = (error as { detail?: unknown }).detail;
    if (typeof detail === "object" && detail !== null && "message" in detail) {
      const message = (detail as { message?: unknown }).message;
      if (typeof message === "string" && message.trim()) return message;
    }
  }
  return toUserMessage(error, fallback);
}

export function formatLeaveDateTime(iso: string | null): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString("zh-CN", { dateStyle: "short", timeStyle: "short" });
}

export function leaveDateRangeText(
  leave: Pick<LeaveView, "startDate" | "endDate" | "days">,
): string {
  if (!leave.startDate || !leave.endDate) return "未填写";
  const days = leave.days ? `（${leave.days} 天）` : "";
  return `${leave.startDate} 至 ${leave.endDate}${days}`;
}

export function leaveReasonSummary(reason: string | null): string {
  const value = trimmed(reason);
  if (!value) return "未填写请假缘由";
  return leaveReasonLength(value) > 36 ? `${Array.from(value).slice(0, 36).join("")}…` : value;
}

/** 从后端错误对象取业务错误码（`detail.code`）；取不到返回 null。 */
export function leaveErrorCode(error: unknown): string | null {
  if (typeof error !== "object" || error === null || !("detail" in error)) return null;
  const detail = (error as { detail?: unknown }).detail;
  if (typeof detail !== "object" || detail === null || !("code" in detail)) return null;
  const code = (detail as { code?: unknown }).code;
  return typeof code === "string" ? code : null;
}
