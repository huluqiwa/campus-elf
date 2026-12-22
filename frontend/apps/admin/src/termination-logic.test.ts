import { ApiError } from "@campus-elf/api-client";
import { describe, expect, it } from "vitest";

import {
  awaitingApprovalHint,
  canFreeze,
  canReviewAppeal,
  canUnfreeze,
  extendDaysError,
  formatTerminationDateTime,
  hasTerminationViewPermission,
  initiatorTypeLabel,
  newTerminationIdempotencyKey,
  normalizeCandidateQuery,
  subjectUserTypeLabel,
  terminationErrorText,
  terminationEventActorLabel,
  terminationEventLabel,
  terminationStatusLabel,
  terminationStatusMeta,
  terminationUserLabel,
  validateTerminationReason,
} from "./termination-logic";

describe("termination-logic 状态与展示标签", () => {
  it("10 档状态都有中文标签与色调；未知状态保留原码不伪装正常", () => {
    expect(terminationStatusLabel("REQUESTED")).toBe("已提交待处理");
    expect(terminationStatusLabel("PENDING_APPROVAL")).toBe("待审批");
    expect(terminationStatusMeta("PENDING_SAAS_REVIEW")).toEqual({
      label: "等待平台复核",
      tone: "warning",
    });
    expect(terminationStatusLabel("RETENTION_READONLY")).toBe("保留期只读");
    expect(terminationStatusLabel("APPEALED")).toBe("申诉复核中");
    expect(terminationStatusLabel("FROZEN")).toBe("冻结中（人工复核）");
    expect(terminationStatusLabel("REJECTED")).toBe("已驳回");
    expect(terminationStatusLabel("DELETED")).toBe("已删除");
    expect(terminationStatusLabel("ANONYMIZED")).toBe("已匿名化");
    expect(terminationStatusLabel("CANCELLED")).toBe("已撤销");
    expect(terminationStatusMeta("FROZEN")).toEqual({
      label: "冻结中（人工复核）",
      tone: "danger",
    });
    expect(terminationStatusMeta("WHAT")).toEqual({
      label: "未知状态（WHAT）",
      tone: "warning",
    });
  });

  it("发起方式、事件类型、账号类型与显示名回退", () => {
    expect(initiatorTypeLabel("SELF")).toBe("本人申请");
    expect(initiatorTypeLabel("ADMIN")).toBe("管理员发起");
    expect(initiatorTypeLabel("OTHER")).toBe("未知方式（OTHER）");
    expect(initiatorTypeLabel(null)).toBe("—");
    expect(terminationEventLabel("submitted")).toBe("提交申请");
    expect(terminationEventLabel("appeal_revoked")).toBe("撤销删除并恢复账号");
    expect(terminationEventLabel("saas_approved")).toBe("平台复核通过");
    expect(terminationEventLabel("saas_rejected")).toBe("平台复核驳回");
    expect(terminationEventLabel("mystery")).toBe("未知事件（mystery）");
    expect(terminationEventActorLabel("saas_approved", null, null)).toBe("平台复核");
    expect(terminationEventActorLabel("saas_rejected", "", null)).toBe("平台复核");
    expect(terminationEventActorLabel("anonymized", null, null)).toBe("系统");
    expect(terminationEventActorLabel("approved", "admin-2", "校方管理员")).toBe("校方管理员");
    expect(subjectUserTypeLabel("student")).toBe("学生");
    expect(subjectUserTypeLabel("other")).toBe("未知类型（other）");
    expect(subjectUserTypeLabel(null)).toBe("—");
    expect(terminationUserLabel(" 李同学 ", "u-2")).toBe("李同学");
    expect(terminationUserLabel(null, "1234567890")).toBe("用户 12345678");
    expect(terminationUserLabel(" ", "")).toBe("用户 未知");
    expect(formatTerminationDateTime(null)).toBe("—");
    expect(formatTerminationDateTime("not-a-date")).toBe("not-a-date");
    expect(formatTerminationDateTime("2026-12-22T08:00:00Z")).not.toBe("");
  });
});

describe("termination-logic 权限与状态门禁", () => {
  const all = [
    "school.account_termination.request",
    "school.account_termination.freeze",
    "school.account_termination.appeal",
  ];

  it("菜单/路由任一权限可进入；空权限不可", () => {
    expect(hasTerminationViewPermission(["school.account_termination.request"])).toBe(true);
    expect(hasTerminationViewPermission(["school.account_termination.freeze"])).toBe(true);
    expect(hasTerminationViewPermission(["school.account_termination.appeal"])).toBe(true);
    expect(hasTerminationViewPermission(["school.approval.todo"])).toBe(false);
    expect(hasTerminationViewPermission([])).toBe(false);
  });

  it("冻结只在 RETENTION_READONLY + 冻结权限成立", () => {
    expect(canFreeze("RETENTION_READONLY", all)).toBe(true);
    expect(canFreeze("RETENTION_READONLY", ["school.account_termination.request"])).toBe(false);
    for (const status of [
      "REQUESTED",
      "PENDING_APPROVAL",
      "APPEALED",
      "FROZEN",
      "REJECTED",
      "DELETED",
      "ANONYMIZED",
      "CANCELLED",
      "UNKNOWN",
    ]) {
      expect(canFreeze(status, all)).toBe(false);
    }
  });

  it("解冻只在 FROZEN + 冻结权限成立；申诉复核只在 APPEALED + 申诉权限成立", () => {
    expect(canUnfreeze("FROZEN", all)).toBe(true);
    expect(canUnfreeze("FROZEN", ["school.account_termination.appeal"])).toBe(false);
    expect(canUnfreeze("RETENTION_READONLY", all)).toBe(false);
    expect(canReviewAppeal("APPEALED", all)).toBe(true);
    expect(canReviewAppeal("APPEALED", ["school.account_termination.freeze"])).toBe(false);
    expect(canReviewAppeal("FROZEN", all)).toBe(false);
  });

  it("待审批只给审批中心提示；待平台复核只给平台复核提示且本校无审批入口", () => {
    expect(awaitingApprovalHint("PENDING_APPROVAL")).toContain("审批中心");
    expect(awaitingApprovalHint("PENDING_SAAS_REVIEW")).toBe("等待平台复核，本校不提供通过/驳回");
    expect(awaitingApprovalHint("RETENTION_READONLY")).toBeNull();
  });
});

describe("termination-logic 校验与幂等键", () => {
  it("必填理由 1–500 码点；可选理由允许空但 ≤500", () => {
    expect(validateTerminationReason("")).toBe("请填写理由");
    expect(validateTerminationReason("   ")).toBe("请填写理由");
    expect(validateTerminationReason("x")).toBeNull();
    expect(validateTerminationReason("😀".repeat(500))).toBeNull();
    expect(validateTerminationReason("😀".repeat(501))).toBe("理由不能超过 500 个字");
    expect(validateTerminationReason("", { required: false })).toBeNull();
    expect(validateTerminationReason("😀".repeat(501), { required: false })).toBe(
      "理由不能超过 500 个字",
    );
  });

  it("顺延天数只接受 0–30 整数（含边界/负数/小数/空）", () => {
    expect(extendDaysError(0)).toBeNull();
    expect(extendDaysError(30)).toBeNull();
    expect(extendDaysError(-1)).toContain("0–30");
    expect(extendDaysError(31)).toContain("0–30");
    expect(extendDaysError(1.5)).toContain("整数");
    expect(extendDaysError(null)).toContain("整数");
    expect(extendDaysError(undefined)).toContain("整数");
  });

  it("候选搜索词去空白并按码点截到 50 字", () => {
    expect(normalizeCandidateQuery("  李老师  ")).toBe("李老师");
    const long = "😀".repeat(51);
    expect(normalizeCandidateQuery(long)).toBe("😀".repeat(50));
  });

  it("幂等键每次生成 term- 前缀且满足后端字符/长度要求", () => {
    const first = newTerminationIdempotencyKey();
    const second = newTerminationIdempotencyKey();
    expect(first).toMatch(/^term-[A-Za-z0-9._:-]{8,128}$/);
    expect(second).toMatch(/^term-[A-Za-z0-9._:-]{8,128}$/);
    expect(first).not.toBe(second);
  });
});

describe("termination-logic 错误文案", () => {
  it("服务端 message 优先；无 message 时按 code 兜底；再兜底通用文案", () => {
    expect(
      terminationErrorText(
        new ApiError("失败", 409, {
          code: "ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS",
          message: "服务端说明",
        }),
        "兜底",
      ),
    ).toBe("服务端说明");
    expect(
      terminationErrorText(
        new ApiError("失败", 409, { code: "ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS" }),
        "兜底",
      ),
    ).toBe("该账号已有进行中的删除/撤权申请");
    expect(
      terminationErrorText(
        new ApiError("失败", 409, { code: "ACCOUNT_TERMINATION_SUBJECT_UNAVAILABLE" }),
        "兜底",
      ),
    ).toContain("不可用");
    expect(
      terminationErrorText(
        new ApiError("失败", 422, { code: "ACCOUNT_TERMINATION_EXTEND_INVALID" }),
        "兜底",
      ),
    ).toContain("0–30");
    expect(
      terminationErrorText(
        new ApiError("失败", 422, { code: "ACCOUNT_TERMINATION_CANDIDATE_QUERY_INVALID" }),
        "兜底",
      ),
    ).toContain("50");
    expect(
      terminationErrorText(new ApiError("失败", 409, { code: "IDEMPOTENCY_KEY_REUSED" }), "兜底"),
    ).toContain("重新打开");
    expect(terminationErrorText(new Error("Failed to fetch"), "兜底")).toBe("兜底");
    expect(terminationErrorText(new ApiError("失败", 500, ["bad"]), "兜底")).toBe("失败");
  });
});
