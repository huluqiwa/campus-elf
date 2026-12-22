import type { MyTerminationView } from "@campus-elf/api-client";
import { describe, expect, it } from "vitest";

import {
  CAMPUS_TERMINATION_APPEAL_CODE,
  CAMPUS_TERMINATION_REQUEST_CODE,
  activeTermination,
  appealableTermination,
  campusTerminationErrorText,
  campusTerminationEventLabel,
  campusTerminationInitiatorLabel,
  campusTerminationOutcomeText,
  campusTerminationStatusMeta,
  formatCampusTerminationDateTime,
  hasCampusTerminationAccess,
  hasCampusTerminationAppealPermission,
  hasCampusTerminationRequestPermission,
  isActiveTermination,
  newCampusTerminationIdempotencyKey,
  submitSelfGate,
  validateAppealReason,
  validateSelfTerminationReason,
} from "./termination-logic";

function item(overrides: Partial<MyTerminationView> = {}): MyTerminationView {
  return {
    id: "term-1",
    status: "PENDING_APPROVAL",
    initiator_type: "SELF",
    retention_start_at: null,
    retention_end_at: null,
    freeze_started_at: null,
    appeal_submitted_at: null,
    created_at: "2026-12-22T08:00:00Z",
    reject_reason: null,
    events: [{ event_type: "submitted", created_at: "2026-12-22T08:00:00Z" }],
    ...overrides,
  };
}

describe("campus termination-logic 状态与文案", () => {
  it("10 档状态有标签与色调；未知状态显示原码", () => {
    expect(campusTerminationStatusMeta("PENDING_APPROVAL")).toEqual({
      label: "等待学校审批",
      tone: "warning",
    });
    expect(campusTerminationStatusMeta("PENDING_SAAS_REVIEW")).toEqual({
      label: "等待平台复核",
      tone: "warning",
    });
    expect(campusTerminationStatusMeta("RETENTION_READONLY").label).toBe("保留期只读");
    expect(campusTerminationStatusMeta("ANONYMIZED").tone).toBe("default");
    expect(campusTerminationStatusMeta("WHAT").label).toBe("未知状态（WHAT）");
  });

  it("事件、发起方式、时间兜底", () => {
    expect(campusTerminationEventLabel("appeal_revoked")).toBe("申诉通过，已恢复账号");
    expect(campusTerminationEventLabel("saas_approved")).toBe("平台复核通过");
    expect(campusTerminationEventLabel("saas_rejected")).toBe("平台复核驳回");
    expect(campusTerminationEventLabel("mystery")).toBe("未知事件（mystery）");
    expect(campusTerminationInitiatorLabel("SELF")).toBe("本人申请");
    expect(campusTerminationInitiatorLabel("ADMIN")).toBe("管理员发起");
    expect(campusTerminationInitiatorLabel("X")).toBe("未知方式（X）");
    expect(campusTerminationInitiatorLabel(null)).toBe("—");
    expect(formatCampusTerminationDateTime(null)).toBe("—");
    expect(formatCampusTerminationDateTime("bad")).toBe("bad");
    expect(formatCampusTerminationDateTime("2026-12-22T08:00:00Z")).not.toBe("");
  });

  it("结果说明区分普通驳回与申诉复核撤销（reject_reason 为空也能说清）", () => {
    expect(
      campusTerminationOutcomeText(
        item({ status: "REJECTED", reject_reason: "材料不足", events: [] }),
      ),
    ).toBe("申请被驳回：材料不足");
    expect(campusTerminationOutcomeText(item({ status: "REJECTED", events: [] }))).toBe(
      "申请已驳回",
    );
    expect(
      campusTerminationOutcomeText(
        item({
          status: "REJECTED",
          reject_reason: null,
          events: [{ event_type: "appeal_revoked", created_at: "2026-12-22T09:00:00Z" }],
        }),
      ),
    ).toBe("申诉复核通过：已撤销删除，账号已恢复启用");
    expect(campusTerminationOutcomeText(item({ status: "PENDING_SAAS_REVIEW" }))).toBe(
      "等待平台复核，平台通过后将进入 5 天只读保留期",
    );
    expect(campusTerminationOutcomeText(item({ status: "FROZEN" }))).toContain("人工复核");
    expect(campusTerminationOutcomeText(item({ status: "CANCELLED" }))).toBeNull();
  });
});

describe("campus termination-logic 权限与门禁", () => {
  it("任一终止权限可进入页面；提交/申诉权限分别判断", () => {
    expect(hasCampusTerminationAccess([CAMPUS_TERMINATION_REQUEST_CODE])).toBe(true);
    expect(hasCampusTerminationAccess([CAMPUS_TERMINATION_APPEAL_CODE])).toBe(true);
    expect(hasCampusTerminationAccess(["campus.leave.create"])).toBe(false);
    expect(hasCampusTerminationRequestPermission([CAMPUS_TERMINATION_REQUEST_CODE])).toBe(true);
    expect(hasCampusTerminationRequestPermission([CAMPUS_TERMINATION_APPEAL_CODE])).toBe(false);
    expect(hasCampusTerminationAppealPermission([CAMPUS_TERMINATION_APPEAL_CODE])).toBe(true);
    expect(hasCampusTerminationAppealPermission([CAMPUS_TERMINATION_REQUEST_CODE])).toBe(false);
  });

  it("有进行中申请时不能再次自助提交；无提交权限也不放行", () => {
    expect(isActiveTermination(item({ status: "REQUESTED" }))).toBe(true);
    expect(isActiveTermination(item({ status: "PENDING_SAAS_REVIEW" }))).toBe(true);
    expect(isActiveTermination(item({ status: "RETENTION_READONLY" }))).toBe(true);
    expect(isActiveTermination(item({ status: "FROZEN" }))).toBe(true);
    expect(isActiveTermination(item({ status: "REJECTED" }))).toBe(false);
    expect(activeTermination([item({ status: "REJECTED" })])).toBeNull();

    expect(submitSelfGate([], [CAMPUS_TERMINATION_REQUEST_CODE]).allowed).toBe(true);
    const blocked = submitSelfGate(
      [item({ status: "PENDING_APPROVAL" })],
      [CAMPUS_TERMINATION_REQUEST_CODE],
    );
    expect(blocked.allowed).toBe(false);
    expect(blocked.hint).toContain("进行中");
    const saasBlocked = submitSelfGate(
      [item({ status: "PENDING_SAAS_REVIEW" })],
      [CAMPUS_TERMINATION_REQUEST_CODE],
    );
    expect(saasBlocked.allowed).toBe(false);
    expect(submitSelfGate([], [CAMPUS_TERMINATION_APPEAL_CODE]).allowed).toBe(false);
  });

  it("申诉只在持申诉权限且存在 RETENTION_READONLY 申请时可提交", () => {
    expect(appealableTermination([item({ status: "RETENTION_READONLY" })], [])).toBeNull();
    expect(
      appealableTermination([item({ status: "APPEALED" })], [CAMPUS_TERMINATION_APPEAL_CODE]),
    ).toBeNull();
    expect(
      appealableTermination(
        [item({ id: "term-2", status: "RETENTION_READONLY" })],
        [CAMPUS_TERMINATION_APPEAL_CODE],
      )?.id,
    ).toBe("term-2");
  });
});

describe("campus termination-logic 校验、幂等键与错误文案", () => {
  it("自助提交理由可空但 ≤500 码点；申诉理由必填且 ≤500 码点", () => {
    expect(validateSelfTerminationReason("")).toBeNull();
    expect(validateSelfTerminationReason("😀".repeat(500))).toBeNull();
    expect(validateSelfTerminationReason("😀".repeat(501))).toContain("500");
    expect(validateAppealReason("   ")).toBe("请填写申诉理由");
    expect(validateAppealReason("有误")).toBeNull();
    expect(validateAppealReason("😀".repeat(501))).toContain("500");
  });

  it("幂等键每次生成 cterm- 前缀且满足后端格式", () => {
    const first = newCampusTerminationIdempotencyKey();
    const second = newCampusTerminationIdempotencyKey();
    expect(first).toMatch(/^cterm-[A-Za-z0-9._:-]{8,128}$/);
    expect(second).toMatch(/^cterm-[A-Za-z0-9._:-]{8,128}$/);
    expect(first).not.toBe(second);
  });

  it("错误文案：服务端 message 优先，错误码兜底，网络异常回退", () => {
    expect(
      campusTerminationErrorText({ detail: { code: "X", message: "服务端说明" } }, "兜底"),
    ).toBe("服务端说明");
    expect(
      campusTerminationErrorText(
        { detail: { code: "ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS" } },
        "兜底",
      ),
    ).toContain("进行中");
    expect(
      campusTerminationErrorText(
        { detail: { code: "ACCOUNT_TERMINATION_NOT_APPEALABLE" } },
        "兜底",
      ),
    ).toContain("可申诉");
    expect(campusTerminationErrorText(new Error("Failed to fetch"), "兜底")).toBe("兜底");
    expect(campusTerminationErrorText(new Error("普通错误"), "兜底")).toBe("普通错误");
    expect(campusTerminationErrorText({}, "兜底")).toBe("兜底");
  });
});
