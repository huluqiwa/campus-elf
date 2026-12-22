import { expect, test, type Page } from "@playwright/test";

import { mockAuth } from "./helpers/auth-mock";
import {
  FIXTURE_CAMPUS_TERMINATIONS,
  mockTerminationApi,
  type TerminationMockOptions,
} from "./helpers/termination-mock";

// M5-DEL-UI C 端账号删除与保留期页（接口 mock）：首页入口权限、无权限提示且不发请求、
// 进度卡片与结果文案（驳回原因 vs 申诉撤销）、自助提交/申诉失败重试复用幂等键、
// 分页加载更多失败重试与首屏失败重试。

const REQUEST = "campus.account_termination.request";
const APPEAL = "campus.account_termination.appeal";

function studentAuth(permissions: string[]) {
  return {
    user: { realm: "tenant" as const, roles: ["student"], permissions },
  };
}

async function setup(
  page: Page,
  options: TerminationMockOptions = {},
  permissions: string[] = [REQUEST],
) {
  const mock = await mockTerminationApi(page, options);
  await mockAuth(page, { authenticated: true, ...studentAuth(permissions) });
  return mock;
}

async function confirmSelfSubmit(page: Page): Promise<void> {
  const confirmDialog = page.locator(".van-dialog:visible");
  await expect(confirmDialog).toContainText("确认申请删除账号");
  await expect(confirmDialog).toContainText("强制退出登录并进入 5 天只读保留期");
  await confirmDialog.locator(".van-dialog__confirm").click();
  await expect(confirmDialog).toHaveCount(0);
}

test("入口与进度展示：任一权限出首页入口；保留期说明、结果文案区分驳回原因与申诉撤销、无申诉码不显示申诉", async ({
  page,
}) => {
  await setup(page, {}, [REQUEST]);

  await page.goto("/");
  await expect(page.getByTestId("go-account-termination")).toBeVisible();
  await page.getByTestId("go-account-termination").click();
  await expect(page).toHaveURL(/\/account-termination$/);
  await expect(page.getByText("5 天只读保留期").first()).toBeVisible();

  await expect(page.getByTestId("campus-termination-submit-btn")).toBeDisabled();
  await expect(page.getByTestId("campus-termination-submit-hint")).toHaveText(
    "你已有进行中的申请，请在下方查看进度",
  );
  await expect(page.getByTestId("campus-termination-item-c-retention")).toBeVisible();
  await expect(page.getByTestId("campus-termination-status-c-retention")).toHaveText("保留期只读");
  await expect(page.getByTestId("campus-termination-outcome-c-retention")).toHaveText(
    "保留期只读中，到期前可提交申诉",
  );
  await expect(page.getByTestId("campus-termination-events-c-retention")).toContainText("申请通过");

  await expect(page.getByTestId("campus-termination-status-c-rejected")).toHaveText("已驳回");
  await expect(page.getByTestId("campus-termination-outcome-c-rejected")).toHaveText(
    "申请被驳回：材料不足",
  );
  await expect(page.getByTestId("campus-termination-outcome-c-revoked")).toHaveText(
    "申诉复核通过：已撤销删除，账号已恢复启用",
  );
  await expect(page.getByTestId("campus-termination-events-c-revoked")).toContainText(
    "申诉通过，已恢复账号",
  );
  await expect(page.getByTestId("campus-termination-appeal-btn")).toHaveCount(0);
});

test("无权限：首页入口隐藏，直达页提示无权限且不发进度请求", async ({ page }) => {
  const mock = await setup(page, {}, ["campus.chat.use"]);

  await page.goto("/");
  await expect(page.getByTestId("go-account-termination")).toHaveCount(0);

  await page.goto("/account-termination");
  await expect(page.getByTestId("campus-termination-forbidden")).toBeVisible();
  expect(mock.captures.campusListCalls).toHaveLength(0);
});

test("申诉：仅持申诉码且处于保留期只读可申诉；空理由拦截、失败保留输入重试复用幂等键并刷新状态", async ({
  page,
}) => {
  const mock = await setup(
    page,
    {
      campusAppealFailure: {
        status: 409,
        code: "ACCOUNT_TERMINATION_NOT_APPEALABLE",
        message: "当前没有可申诉的保留期申请",
        times: 1,
      },
    },
    [APPEAL],
  );

  await page.goto("/account-termination");
  await expect(page.getByTestId("campus-termination-submit-btn")).toHaveCount(0);
  const appealBtn = page.getByTestId("campus-termination-appeal-btn");
  await expect(appealBtn).toHaveCount(1);
  await appealBtn.click();

  const popup = page.getByTestId("campus-termination-appeal-popup");
  await expect(popup).toBeVisible();
  await page.getByTestId("campus-termination-appeal-confirm").click();
  await expect(page.getByTestId("campus-termination-appeal-error")).toHaveText("请填写申诉理由");
  expect(mock.captures.campusAppealCalls).toHaveLength(0);

  await page
    .getByTestId("campus-termination-appeal-reason")
    .locator("textarea")
    .fill("保留期内提出异议");
  await expect(page.getByTestId("campus-termination-appeal-counter")).toHaveText("8/500");
  await page.getByTestId("campus-termination-appeal-confirm").click();
  await expect(page.getByTestId("campus-termination-appeal-error")).toHaveText(
    "当前没有可申诉的保留期申请",
  );
  await expect(popup).toBeVisible();
  expect(mock.captures.campusAppealCalls).toHaveLength(1);
  expect(mock.captures.campusAppealCalls[0]?.body).toEqual({ reason: "保留期内提出异议" });
  expect(mock.captures.campusAppealCalls[0]?.idempotencyKey).toMatch(/^cterm-/);

  await page.getByTestId("campus-termination-appeal-confirm").click();
  await expect(popup).toBeHidden();
  await expect(page.getByTestId("campus-termination-status-c-retention")).toHaveText("申诉处理中");
  await expect(page.getByTestId("campus-termination-outcome-c-retention")).toHaveText(
    "申诉已提交，等待学校复核",
  );
  await expect(page.getByTestId("campus-termination-appeal-btn")).toHaveCount(0);
  expect(mock.captures.campusAppealCalls).toHaveLength(2);
  expect(mock.captures.campusAppealCalls[1]?.idempotencyKey).toBe(
    mock.captures.campusAppealCalls[0]?.idempotencyKey,
  );
  expect(mock.captures.campusAppealCalls[1]?.body).toEqual(
    mock.captures.campusAppealCalls[0]?.body,
  );
});

test("自助提交：无进行中申请可提交；失败保留弹窗与输入，重试复用幂等键并刷新为等待审批", async ({
  page,
}) => {
  const mock = await setup(
    page,
    {
      campus: [],
      campusSubmitFailure: {
        status: 409,
        code: "ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS",
        message: "你已有进行中的账号删除/撤权申请",
        times: 1,
      },
    },
    [REQUEST],
  );

  await page.goto("/");
  await page.getByTestId("go-account-termination").click();
  await expect(page.getByTestId("campus-termination-empty")).toBeVisible();
  const submitBtn = page.getByTestId("campus-termination-submit-btn");
  await expect(submitBtn).toBeEnabled();
  await submitBtn.click();

  const popup = page.getByTestId("campus-termination-submit-popup");
  await expect(popup).toBeVisible();
  await page
    .getByTestId("campus-termination-submit-reason")
    .locator("textarea")
    .fill("即将毕业离校");
  await expect(page.getByTestId("campus-termination-submit-counter")).toHaveText("6/500");
  await page.getByTestId("campus-termination-submit-confirm").click();
  await confirmSelfSubmit(page);
  await expect(page.getByTestId("campus-termination-submit-error")).toHaveText(
    "你已有进行中的账号删除/撤权申请",
  );
  await expect(popup).toBeVisible();
  expect(mock.captures.campusSubmitCalls).toHaveLength(1);
  expect(mock.captures.campusSubmitCalls[0]?.body).toEqual({ reason: "即将毕业离校" });
  expect(mock.captures.campusSubmitCalls[0]?.idempotencyKey).toMatch(/^cterm-/);

  await page.getByTestId("campus-termination-submit-confirm").click();
  await confirmSelfSubmit(page);
  await expect(popup).toBeHidden();
  await expect(page.getByTestId("campus-termination-item-c-new-1")).toBeVisible();
  await expect(page.getByTestId("campus-termination-status-c-new-1")).toHaveText("等待学校审批");
  await expect(page.getByTestId("campus-termination-outcome-c-new-1")).toHaveText(
    "等待学校审批，审批通过后将进入 5 天只读保留期",
  );
  await expect(submitBtn).toBeDisabled();
  await expect(page.getByTestId("campus-termination-submit-hint")).toHaveText(
    "你已有进行中的申请，请在下方查看进度",
  );
  expect(mock.captures.campusSubmitCalls).toHaveLength(2);
  expect(mock.captures.campusSubmitCalls[1]?.idempotencyKey).toBe(
    mock.captures.campusSubmitCalls[0]?.idempotencyKey,
  );
  expect(mock.captures.campusSubmitCalls[1]?.body).toEqual(
    mock.captures.campusSubmitCalls[0]?.body,
  );
});

test("分页：加载更多失败保留已加载卡片，底部重试成功后补齐且游标透传", async ({ page }) => {
  const mock = await setup(
    page,
    {
      campus: FIXTURE_CAMPUS_TERMINATIONS,
      campusPageSize: 2,
      campusFailRequests: [2],
    },
    [REQUEST],
  );

  await page.goto("/account-termination");
  await expect(page.getByTestId("campus-termination-item-c-retention")).toBeVisible();
  await expect(page.getByTestId("campus-termination-item-c-rejected")).toBeVisible();
  await expect(page.getByTestId("campus-termination-item-c-revoked")).toHaveCount(0);

  await page.getByTestId("campus-termination-load-more").click();
  await expect(page.getByTestId("campus-termination-load-more-error")).toContainText(
    "申请进度加载失败",
  );
  await expect(page.getByTestId("campus-termination-item-c-retention")).toBeVisible();
  await expect(page.getByTestId("campus-termination-item-c-rejected")).toBeVisible();
  await expect(page.getByTestId("campus-termination-item-c-revoked")).toHaveCount(0);

  await page.getByTestId("campus-termination-load-more-retry").click();
  await expect(page.getByTestId("campus-termination-item-c-revoked")).toBeVisible();
  await expect(page.getByTestId("campus-termination-load-more")).toHaveCount(0);
  expect(mock.captures.campusListCalls.at(-1)).toContain("cursor=2");
});

test("首屏失败：显示错误与重试，重试成功后恢复列表", async ({ page }) => {
  await setup(page, { campusFailRequests: [1] }, [REQUEST]);

  await page.goto("/account-termination");
  await expect(page.getByTestId("campus-termination-error")).toContainText("申请进度加载失败");
  await page.getByTestId("campus-termination-retry").click();
  await expect(page.getByTestId("campus-termination-item-c-retention")).toBeVisible();
});

test("待平台复核与平台决定：状态/结果文案/事件标签可见，进行中禁止再次提交", async ({ page }) => {
  await setup(
    page,
    {
      campus: [
        {
          id: "c-saas-wait",
          status: "PENDING_SAAS_REVIEW",
          initiator_type: "SELF",
          retention_start_at: null,
          retention_end_at: null,
          freeze_started_at: null,
          appeal_submitted_at: null,
          created_at: "2026-12-22T08:00:00Z",
          reject_reason: null,
          events: [{ event_type: "submitted", created_at: "2026-12-22T08:00:00Z" }],
        },
        {
          id: "c-saas-approved",
          status: "RETENTION_READONLY",
          initiator_type: "ADMIN",
          retention_start_at: "2026-12-22T10:00:00Z",
          retention_end_at: "2026-12-27T10:00:00Z",
          freeze_started_at: null,
          appeal_submitted_at: null,
          created_at: "2026-12-22T08:00:00Z",
          reject_reason: null,
          events: [
            { event_type: "submitted", created_at: "2026-12-22T08:00:00Z" },
            { event_type: "saas_approved", created_at: "2026-12-22T10:00:00Z" },
          ],
        },
        {
          id: "c-saas-rejected",
          status: "REJECTED",
          initiator_type: "ADMIN",
          retention_start_at: null,
          retention_end_at: null,
          freeze_started_at: null,
          appeal_submitted_at: null,
          created_at: "2026-12-21T08:00:00Z",
          reject_reason: "需补充离职证明",
          events: [
            { event_type: "submitted", created_at: "2026-12-21T08:00:00Z" },
            { event_type: "saas_rejected", created_at: "2026-12-22T09:00:00Z" },
          ],
        },
      ],
    },
    [REQUEST],
  );

  await page.goto("/account-termination");
  await expect(page.getByTestId("campus-termination-status-c-saas-wait")).toHaveText(
    "等待平台复核",
  );
  await expect(page.getByTestId("campus-termination-outcome-c-saas-wait")).toHaveText(
    "等待平台复核，平台通过后将进入 5 天只读保留期",
  );
  await expect(page.getByTestId("campus-termination-submit-btn")).toBeDisabled();
  await expect(page.getByTestId("campus-termination-submit-hint")).toHaveText(
    "你已有进行中的申请，请在下方查看进度",
  );
  await expect(page.getByTestId("campus-termination-status-c-saas-approved")).toHaveText(
    "保留期只读",
  );
  await expect(page.getByTestId("campus-termination-events-c-saas-approved")).toContainText(
    "平台复核通过",
  );
  await expect(page.getByTestId("campus-termination-outcome-c-saas-rejected")).toHaveText(
    "申请被驳回：需补充离职证明",
  );
  await expect(page.getByTestId("campus-termination-events-c-saas-rejected")).toContainText(
    "平台复核驳回",
  );
});
