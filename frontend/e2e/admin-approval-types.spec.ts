import { expect, test, type Page } from "@playwright/test";

import { mockAuth } from "./helpers/auth-mock";
import { mockApprovalsApi } from "./helpers/approval-mock";
import { mockOrgApi } from "./helpers/org-mock";

// M5-APV-05B 审批超时配置页（接口 mock）：权限菜单/路由守卫、配置列表、前端校验与 PUT、服务端 422 兜底。

async function fillNumber(page: Page, testId: string, value: number): Promise<void> {
  const input = page.getByTestId(testId).locator("input");
  await input.fill(String(value));
  await input.press("Tab");
}

test("有 config 权限：菜单与路由可用，三类审批配置与启用状态可见", async ({ page }) => {
  await mockApprovalsApi(page);
  await mockAuth(page, {
    authenticated: true,
    user: { permissions: ["school.approval.config"] },
  });
  await mockOrgApi(page);

  await page.goto("/");
  await expect(page.getByRole("menuitem", { name: "审批超时配置" })).toBeVisible();
  await page.getByRole("menuitem", { name: "审批超时配置" }).click();
  await expect(page).toHaveURL(/\/settings\/approval-types$/);

  const table = page.getByTestId("approval-type-table");
  await expect(table).toBeVisible();
  await expect(table.locator(".el-table__row")).toHaveCount(3);
  await expect(table).toContainText("知识库文档版本审批");
  await expect(table).toContainText("请假审批");
  await expect(table).toContainText("账号删除/撤权审批");
  await expect(table).toContainText("24 小时");
  await expect(table).toContainText("启用中");
});

test("缺 config 权限：菜单不出现，直连 /settings/approval-types → 403 页", async ({ page }) => {
  await mockApprovalsApi(page);
  await mockAuth(page, {
    authenticated: true,
    user: { permissions: ["school.approval.todo", "school.kb.approval"] },
  });
  await mockOrgApi(page);

  await page.goto("/");
  await expect(page.getByRole("menuitem", { name: "审批超时配置" })).toHaveCount(0);

  await page.goto("/settings/approval-types");
  await expect(page.getByText("你没有访问该页面的权限")).toBeVisible();
});

test("配置校验：升级≤提醒/理由空白阻止 PUT；合法输入 PUT 成功并更新该行", async ({ page }) => {
  const mock = await mockApprovalsApi(page);
  await mockAuth(page, {
    authenticated: true,
    user: { permissions: ["school.approval.config"] },
  });

  await page.goto("/settings/approval-types");
  await expect(page.getByTestId("approval-type-table")).toContainText("请假审批");

  await page.getByTestId("approval-type-edit-LEAVE").click();
  const dialog = page.getByTestId("approval-type-dialog");
  await expect(dialog).toBeVisible();

  await fillNumber(page, "approval-type-remind-input", 48);
  await fillNumber(page, "approval-type-escalate-input", 48);
  await dialog.getByTestId("approval-type-save").click();
  await expect(dialog.getByTestId("approval-type-escalate-error")).toContainText("晚于提醒");
  await expect(dialog.getByTestId("approval-type-reason-error")).toContainText("请填写修改理由");
  expect(mock.captures.typeConfigUpdateCalls).toHaveLength(0);

  await fillNumber(page, "approval-type-remind-input", 30);
  await fillNumber(page, "approval-type-escalate-input", 60);
  await dialog.getByTestId("approval-type-reason-input").fill("调整请假阈值");
  await dialog.getByTestId("approval-type-save").click();

  await expect(dialog).toBeHidden();
  expect(mock.captures.typeConfigUpdateCalls).toEqual([
    {
      code: "LEAVE",
      body: {
        remind_after_hours: 30,
        escalate_after_hours: 60,
        reason: "调整请假阈值",
      },
    },
  ]);
  const leaveRow = page.getByTestId("approval-type-row-LEAVE").locator("xpath=ancestor::tr");
  await expect(leaveRow).toContainText("30 小时");
  await expect(leaveRow).toContainText("60 小时");
});

test("后端 422：以服务端 message 为准，弹窗保留且本地行不变", async ({ page }) => {
  const mock = await mockApprovalsApi(page, {
    typeConfigSaveFailure: {
      status: 422,
      code: "APPROVAL_TIMEOUT_CONFIG_INVALID",
      message: "服务端校验：升级小时必须晚于提醒小时",
    },
  });
  await mockAuth(page, {
    authenticated: true,
    user: { permissions: ["school.approval.config"] },
  });

  await page.goto("/settings/approval-types");
  await page.getByTestId("approval-type-edit-LEAVE").click();
  const dialog = page.getByTestId("approval-type-dialog");
  await fillNumber(page, "approval-type-remind-input", 30);
  await fillNumber(page, "approval-type-escalate-input", 60);
  await dialog.getByTestId("approval-type-reason-input").fill("调整阈值");
  await dialog.getByTestId("approval-type-save").click();

  await expect(dialog.getByTestId("approval-type-save-error")).toContainText(
    "服务端校验：升级小时必须晚于提醒小时",
  );
  await expect(dialog).toBeVisible();
  expect(mock.captures.typeConfigUpdateCalls).toHaveLength(1);
  const leaveRow = page.getByTestId("approval-type-row-LEAVE").locator("xpath=ancestor::tr");
  await expect(leaveRow).toContainText("24 小时");
  await expect(leaveRow).toContainText("48 小时");
});
