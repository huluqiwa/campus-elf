import { expect, test, type Page } from "@playwright/test";

import { mockAuth } from "./helpers/auth-mock";
import { mockTerminationApi, terminationDetail } from "./helpers/termination-mock";

// M5-DEL-UI 账号删除/撤权管理页（接口 mock）：
// 任一读权限菜单/路由、列表游标与筛选、详情字段与状态/权限门禁、冻结→解冻、
// 申诉复核、发起远程搜索与失败重试复用幂等键、审批入口只在审批中心。
// mock 判据手抄后端（见 termination-mock.ts）——真实栈由后端集成/业务测试兜底。

const REQUEST = "school.account_termination.request";
const FREEZE = "school.account_termination.freeze";
const APPEAL = "school.account_termination.appeal";

async function chooseOption(page: Page, selectTestId: string, optionText: string): Promise<void> {
  await page.getByTestId(selectTestId).click();
  await page.locator(".el-select-dropdown__item:visible", { hasText: optionText }).first().click();
}

test("菜单与路由：只持任一账号终止权限即可见菜单与进入页面；无关权限直连 403", async ({ page }) => {
  await mockTerminationApi(page);
  await mockAuth(page, {
    authenticated: true,
    user: { permissions: [APPEAL] },
  });

  await page.goto("/");
  await expect(page.getByRole("menuitem", { name: "账号删除/撤权" })).toBeVisible();
  await page.getByRole("menuitem", { name: "账号删除/撤权" }).click();
  await expect(page).toHaveURL(/\/account-terminations$/);
  await expect(page.getByTestId("admin-terminations-table")).toBeVisible();
  await expect(page.getByTestId("termination-create-btn")).toHaveCount(0);
  await expect(page.getByTestId("admin-terminations-forbidden")).toHaveCount(0);
});

test("无账号终止权限：菜单不出现，直连 /account-terminations 到 403 页且不发列表请求", async ({
  page,
}) => {
  const mock = await mockTerminationApi(page);
  await mockAuth(page, {
    authenticated: true,
    user: { permissions: ["school.personnel.view"] },
  });

  await page.goto("/");
  await expect(page.getByRole("menuitem", { name: "人员管理" })).toBeVisible();
  await expect(page.getByRole("menuitem", { name: "账号删除/撤权" })).toHaveCount(0);

  await page.goto("/account-terminations");
  await expect(page.getByText("你没有访问该页面的权限")).toBeVisible();
  expect(mock.captures.listUrls).toHaveLength(0);
});

test("列表：游标栈上一页/下一页与当前页、状态/发起方式筛选重置并透传、无结果显示空态", async ({
  page,
}) => {
  const mock = await mockTerminationApi(page, { bPageSize: 2 });
  await mockAuth(page, { authenticated: true, user: { permissions: [REQUEST] } });

  await page.goto("/account-terminations");
  const table = page.getByTestId("admin-terminations-table");
  await expect(table.locator(".el-table__row")).toHaveCount(2);
  await expect(page.getByTestId("termination-subject-term-pending")).toContainText("李同学");
  await expect(page.getByTestId("termination-status-term-pending")).toHaveText("待审批");
  await expect(page.getByTestId("termination-page-info")).toHaveText("第 1 页");
  await expect(page.getByTestId("termination-prev")).toBeDisabled();
  await expect(page.getByTestId("termination-next")).toBeEnabled();

  await page.getByTestId("termination-next").click();
  await expect(page.getByTestId("termination-subject-term-frozen")).toBeVisible();
  await expect(page.getByTestId("termination-subject-term-appealed")).toBeVisible();
  await expect(page.getByTestId("termination-page-info")).toHaveText("第 2 页");
  await expect(page.getByTestId("termination-next")).toBeDisabled();
  expect(mock.captures.listUrls[1]).toContain("cursor=2");

  await page.getByTestId("termination-prev").click();
  await expect(page.getByTestId("termination-subject-term-pending")).toBeVisible();
  await expect(page.getByTestId("termination-page-info")).toHaveText("第 1 页");
  expect(mock.captures.listUrls[2]).not.toContain("cursor=");

  await chooseOption(page, "termination-status-filter", "保留期只读");
  await expect(table.locator(".el-table__row")).toHaveCount(1);
  await expect(page.getByTestId("termination-subject-term-retention")).toBeVisible();
  await expect(page.getByTestId("termination-page-info")).toHaveText("第 1 页");
  expect(mock.captures.listUrls[3]).toContain("status=RETENTION_READONLY");

  await chooseOption(page, "termination-initiator-filter", "本人申请");
  await expect(table.locator(".el-table__empty-text")).toHaveText("暂无账号删除/撤权申请");
  expect(mock.captures.listUrls.at(-1)).toContain("initiator_type=SELF");
  expect(mock.captures.listUrls.at(-1)).toContain("status=RETENTION_READONLY");
});

test("列表首屏失败：横幅显示未加载提示与服务端消息，重试成功后恢复表格", async ({ page }) => {
  await mockTerminationApi(page, { listFailRequests: [1] });
  await mockAuth(page, { authenticated: true, user: { permissions: [REQUEST] } });

  await page.goto("/account-terminations");
  const table = page.getByTestId("admin-terminations-table");
  await expect(page.getByTestId("admin-terminations-stale-alert")).toContainText(
    "数据可能不是最新（尚未成功加载过）",
  );
  await expect(page.getByTestId("admin-terminations-stale-message")).toHaveText("申请列表加载失败");
  await expect(table.locator(".el-table__empty-text")).toHaveText("加载失败，请点击重试");

  await page.getByTestId("admin-terminations-stale-retry").click();
  await expect(page.getByTestId("admin-terminations-stale-alert")).toHaveCount(0);
  await expect(table.locator(".el-table__row")).toHaveCount(4);
});

test("翻页失败：保留旧行与当前页，挂「数据可能不是最新」横幅；重试成功切到目标页", async ({
  page,
}) => {
  const mock = await mockTerminationApi(page, { bPageSize: 2, listFailRequests: [2] });
  await mockAuth(page, { authenticated: true, user: { permissions: [REQUEST] } });

  await page.goto("/account-terminations");
  const table = page.getByTestId("admin-terminations-table");
  await expect(table.locator(".el-table__row")).toHaveCount(2);
  await expect(page.getByTestId("termination-subject-term-pending")).toBeVisible();

  await page.getByTestId("termination-next").click();
  await expect(page.getByTestId("admin-terminations-stale-alert")).toContainText(
    "数据可能不是最新（上次成功",
  );
  await expect(page.getByTestId("admin-terminations-stale-message")).toHaveText("申请列表加载失败");
  await expect(table.locator(".el-table__row")).toHaveCount(2);
  await expect(page.getByTestId("termination-subject-term-pending")).toBeVisible();
  await expect(page.getByTestId("termination-page-info")).toHaveText("第 1 页");

  await page.getByTestId("admin-terminations-stale-retry").click();
  await expect(page.getByTestId("admin-terminations-stale-alert")).toHaveCount(0);
  await expect(page.getByTestId("termination-subject-term-frozen")).toBeVisible();
  await expect(page.getByTestId("termination-page-info")).toHaveText("第 2 页");
  expect(mock.captures.listUrls.at(-1)).toContain("cursor=2");
});

test("详情：最小字段与事件可见，待审批只提示去审批中心，不提供第二套通过/驳回", async ({
  page,
}) => {
  const mock = await mockTerminationApi(page);
  await mockAuth(page, { authenticated: true, user: { permissions: [APPEAL] } });

  await page.goto("/account-terminations");
  await page.getByTestId("termination-detail-btn-term-pending").click();
  const drawer = page.getByTestId("termination-detail-drawer");
  await expect(drawer.getByTestId("termination-detail-subject")).toHaveText("李同学");
  await expect(drawer.getByTestId("termination-detail-status")).toHaveText("待审批");
  await expect(drawer.getByTestId("termination-detail-subject-type")).toHaveText("学生");
  await expect(drawer.getByTestId("termination-detail-initiator")).toHaveText("管理员发起");
  await expect(drawer.getByTestId("termination-detail-requested-by")).toHaveText("管理员张");
  await expect(drawer.getByTestId("termination-detail-reason")).toHaveText("违规撤权");
  await expect(drawer.getByTestId("termination-detail-approval-id")).toHaveText("apv-term-1");
  await expect(drawer.getByTestId("termination-event-type-0")).toHaveText("提交申请");
  await expect(drawer.getByTestId("termination-approval-hint")).toHaveText(
    "等待审批中心处理，本页不提供通过/驳回",
  );
  await expect(drawer.getByTestId("termination-freeze-btn")).toHaveCount(0);
  await expect(drawer.getByTestId("termination-unfreeze-btn")).toHaveCount(0);
  await expect(drawer.getByTestId("termination-review-appeal-btn")).toHaveCount(0);
  await expect(drawer.getByTestId("termination-detail-proof-generated")).toHaveCount(0);
  await drawer.getByTestId("termination-detail-close").click();
  await expect(drawer).toBeHidden();

  await page.getByTestId("termination-detail-btn-term-appealed").click();
  await expect(drawer.getByTestId("termination-detail-status")).toHaveText("申诉复核中");
  await expect(drawer.getByTestId("termination-detail-appeal-at")).toBeVisible();
  await expect(drawer.getByTestId("termination-review-appeal-btn")).toBeVisible();
  await expect(drawer.getByTestId("termination-freeze-btn")).toHaveCount(0);
  expect(mock.captures.detailIds).toEqual(["term-pending", "term-appealed"]);
});

test("冻结→解冻：状态/按钮切换、解冻顺延 3 天、幂等键每次打开重新生成并刷新列表", async ({
  page,
}) => {
  const mock = await mockTerminationApi(page);
  await mockAuth(page, { authenticated: true, user: { permissions: [FREEZE] } });

  await page.goto("/account-terminations");
  await page.getByTestId("termination-detail-btn-term-retention").click();
  const drawer = page.getByTestId("termination-detail-drawer");
  await expect(drawer.getByTestId("termination-detail-status")).toHaveText("保留期只读");
  await drawer.getByTestId("termination-freeze-btn").click();

  const actionDialog = page.getByTestId("termination-action-dialog");
  await expect(actionDialog).toContainText("冻结保留期");
  await actionDialog.getByTestId("termination-action-reason").fill("本人提出异议，转人工复核");
  await actionDialog.getByTestId("termination-action-confirm").click();

  await expect(drawer.getByTestId("termination-detail-status")).toHaveText("冻结中（人工复核）");
  await expect(drawer.getByTestId("termination-detail-freeze-reason")).toHaveText(
    "本人提出异议，转人工复核",
  );
  await expect(drawer.getByTestId("termination-unfreeze-btn")).toBeVisible();
  await expect(drawer.getByTestId("termination-freeze-btn")).toHaveCount(0);
  expect(mock.captures.freezeCalls).toHaveLength(1);
  expect(mock.captures.freezeCalls[0]?.body).toEqual({ reason: "本人提出异议，转人工复核" });
  expect(mock.captures.freezeCalls[0]?.idempotencyKey).toMatch(/^term-/);

  await drawer.getByTestId("termination-unfreeze-btn").click();
  await expect(actionDialog).toContainText("解冻并恢复保留期");
  await actionDialog.getByTestId("termination-action-extend-days").locator("input").fill("3");
  await actionDialog.getByTestId("termination-action-reason").fill("复核完成，顺延三天");
  await actionDialog.getByTestId("termination-action-confirm").click();

  await expect(drawer.getByTestId("termination-detail-status")).toHaveText("保留期只读");
  await expect(drawer.getByTestId("termination-detail-freeze-reason")).toHaveCount(0);
  await expect(drawer.getByTestId("termination-freeze-btn")).toBeVisible();
  expect(mock.captures.unfreezeCalls).toHaveLength(1);
  expect(mock.captures.unfreezeCalls[0]?.body).toEqual({
    reason: "复核完成，顺延三天",
    extend_days: 3,
  });
  expect(mock.captures.unfreezeCalls[0]?.idempotencyKey).toMatch(/^term-/);
  expect(mock.captures.unfreezeCalls[0]?.idempotencyKey).not.toBe(
    mock.captures.freezeCalls[0]?.idempotencyKey,
  );
  await expect.poll(() => mock.captures.listUrls.length).toBeGreaterThan(1);
});

test("申诉复核：仅持申诉权限可处理 APPEALED 单；撤销后详情/列表状态与事件同步", async ({
  page,
}) => {
  const mock = await mockTerminationApi(page);
  await mockAuth(page, { authenticated: true, user: { permissions: [APPEAL] } });

  await page.goto("/account-terminations");
  await page.getByTestId("termination-detail-btn-term-appealed").click();
  const drawer = page.getByTestId("termination-detail-drawer");
  await drawer.getByTestId("termination-review-appeal-btn").click();

  const actionDialog = page.getByTestId("termination-action-dialog");
  await expect(actionDialog).toContainText("处理申诉");
  await actionDialog.getByTestId("termination-review-revoke").click();
  await actionDialog.getByTestId("termination-action-reason").fill("申诉属实，恢复账号");
  await actionDialog.getByTestId("termination-action-confirm").click();

  const box = page.locator(".el-message-box");
  await expect(box).toContainText("恢复该账号为启用状态");
  await expect(box).toContainText("该操作不可撤回");
  await box.locator(".el-message-box__btns .el-button:not(.el-button--primary)").click();
  await expect(box).toHaveCount(0);
  await expect(actionDialog).toBeVisible();
  expect(mock.captures.reviewCalls).toHaveLength(0);

  await actionDialog.getByTestId("termination-action-confirm").click();
  await expect(box).toContainText("恢复该账号为启用状态");
  await box.locator(".el-message-box__btns .el-button--primary").click();

  await expect(drawer.getByTestId("termination-detail-status")).toHaveText("已驳回");
  await expect(drawer.getByTestId("termination-event-type-3")).toHaveText("撤销删除并恢复账号");
  await expect(drawer.getByTestId("termination-review-appeal-btn")).toHaveCount(0);
  expect(mock.captures.reviewCalls).toHaveLength(1);
  expect(mock.captures.reviewCalls[0]?.id).toBe("term-appealed");
  expect(mock.captures.reviewCalls[0]?.body).toEqual({
    decision: "revoke",
    reason: "申诉属实，恢复账号",
  });
  expect(mock.captures.reviewCalls[0]?.idempotencyKey).toMatch(/^term-/);
  await expect(page.getByTestId("termination-status-term-appealed")).toHaveText("已驳回");
});

test("发起：远程搜索候选、空理由拦截、首次失败后重试复用同一幂等键并刷新列表", async ({ page }) => {
  const mock = await mockTerminationApi(page, {
    submitFailure: {
      status: 409,
      code: "ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS",
      message: "该账号已有进行中的删除/撤权申请",
      times: 1,
    },
  });
  await mockAuth(page, { authenticated: true, user: { permissions: [REQUEST] } });

  await page.goto("/account-terminations");
  await page.getByTestId("termination-create-btn").click();
  const dialog = page.getByTestId("termination-submit-dialog");
  await expect(dialog).toBeVisible();
  await expect.poll(() => mock.captures.candidateUrls.length).toBeGreaterThan(0);

  const select = dialog.getByTestId("termination-submit-candidate");
  await select.click();
  await select.locator("input").fill("王");
  await expect
    .poll(() => mock.captures.candidateUrls.some((url) => url.includes("q=%E7%8E%8B")))
    .toBe(true);
  await page.locator(".el-select-dropdown__item:visible", { hasText: "王老师（教师）" }).click();

  await dialog.getByTestId("termination-submit-confirm").click();
  await expect(dialog.getByTestId("termination-submit-error")).toHaveText("请填写理由");
  expect(mock.captures.submitCalls).toHaveLength(0);

  await dialog.getByTestId("termination-submit-reason").fill("多次违规");
  await expect(dialog.getByTestId("termination-submit-reason-counter")).toHaveText("4/500");
  await dialog.getByTestId("termination-submit-confirm").click();
  await expect(dialog.getByTestId("termination-submit-error")).toHaveText(
    "该账号已有进行中的删除/撤权申请",
  );
  await expect(dialog).toBeVisible();
  expect(mock.captures.submitCalls).toHaveLength(1);
  expect(mock.captures.submitCalls[0]?.body).toEqual({
    subject_user_id: "subject-3",
    reason: "多次违规",
  });
  expect(mock.captures.submitCalls[0]?.idempotencyKey).toMatch(/^term-/);

  await dialog.getByTestId("termination-submit-confirm").click();
  await expect(dialog).toBeHidden();
  await expect(page.getByTestId("termination-subject-term-new-1")).toContainText("王老师");
  await expect(page.getByTestId("termination-status-term-new-1")).toHaveText("待审批");
  expect(mock.captures.submitCalls).toHaveLength(2);
  expect(mock.captures.submitCalls[1]?.idempotencyKey).toBe(
    mock.captures.submitCalls[0]?.idempotencyKey,
  );
  expect(mock.captures.submitCalls[1]?.body).toEqual(mock.captures.submitCalls[0]?.body);
});

test("待平台复核：筛选/状态/提示/平台事件操作人可见，本校页不提供通过/驳回/申诉/冻结入口", async ({
  page,
}) => {
  const saasPending = terminationDetail({
    id: "term-saas",
    status: "PENDING_SAAS_REVIEW",
    subject_display_name: "超管老师",
    subject_user_type: "school_admin",
    reason: "唯一超管离职",
    approval_request_id: null,
    events: [
      {
        event_type: "submitted",
        created_at: "2026-12-22T08:00:00Z",
        actor_id: "admin-1",
        actor_display_name: "管理员张",
        reason: "唯一超管离职",
      },
      {
        event_type: "saas_approved",
        created_at: "2026-12-22T09:00:00Z",
        actor_id: null,
        actor_display_name: null,
        reason: "核实离职材料",
      },
      {
        event_type: "saas_rejected",
        created_at: "2026-12-22T10:00:00Z",
        actor_id: null,
        actor_display_name: null,
        reason: "需补充材料",
      },
    ],
  });
  const mock = await mockTerminationApi(page, { terminations: [saasPending] });
  await mockAuth(page, { authenticated: true, user: { permissions: [REQUEST, FREEZE, APPEAL] } });

  await page.goto("/account-terminations");
  await expect(page.getByTestId("termination-status-term-saas")).toHaveText("等待平台复核");
  await chooseOption(page, "termination-status-filter", "等待平台复核");
  await expect(mock.captures.listUrls.at(-1)).toContain("status=PENDING_SAAS_REVIEW");

  await page.getByTestId("termination-detail-btn-term-saas").click();
  const drawer = page.getByTestId("termination-detail-drawer");
  await expect(drawer.getByTestId("termination-detail-status")).toHaveText("等待平台复核");
  await expect(drawer.getByTestId("termination-detail-subject-type")).toHaveText("校方管理员");
  await expect(drawer.getByTestId("termination-detail-approval-id")).toHaveText("—");
  await expect(drawer.getByTestId("termination-approval-hint")).toHaveText(
    "等待平台复核，本校不提供通过/驳回",
  );
  await expect(drawer.getByTestId("termination-event-type-1")).toHaveText("平台复核通过");
  await expect(drawer.getByTestId("termination-event-type-2")).toHaveText("平台复核驳回");
  await expect(drawer.locator(".event-meta").nth(1)).toContainText("平台复核");
  await expect(drawer.locator(".event-meta").nth(2)).toContainText("平台复核");
  await expect(drawer.getByTestId("termination-freeze-btn")).toHaveCount(0);
  await expect(drawer.getByTestId("termination-unfreeze-btn")).toHaveCount(0);
  await expect(drawer.getByTestId("termination-review-appeal-btn")).toHaveCount(0);
});
