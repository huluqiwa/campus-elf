import { expect, test, type Page } from "@playwright/test";

import { mockAuth } from "./helpers/auth-mock";
import {
  FIXTURE_CAMPUS_MESSAGES,
  mockMessagesApi,
  type MessageMock,
  type MessageMockOptions,
} from "./helpers/message-mock";

// M5-MSG-UI C 端消息中心（接口 mock）：首页入口权限、无权限提示且不发请求、
// 只读收件箱「加载更多」、详情底部弹窗、加载更多失败保留已加载消息并底部重试、空态/首屏失败重试。

const VIEW = ["campus.message.view"];

function studentAuth(permissions: string[]) {
  return {
    user: { realm: "tenant" as const, roles: ["student"], permissions },
  };
}

async function setup(
  page: Page,
  options: MessageMockOptions = {},
  permissions: string[] = VIEW,
): Promise<MessageMock> {
  const mock = await mockMessagesApi(page, options);
  await mockAuth(page, { authenticated: true, ...studentAuth(permissions) });
  return mock;
}

test("首页入口权限：持 campus.message.view 显示并可进入；无权限不显示且直达页提示且不发请求", async ({
  page,
}) => {
  await setup(page, {}, VIEW);
  await page.goto("/");
  await expect(page.getByTestId("go-messages")).toBeVisible();
  await page.getByTestId("go-messages").click();
  await expect(page).toHaveURL(/\/messages$/);
  await expect(page.getByTestId("campus-message-item-campus-1")).toBeVisible();

  await page.unrouteAll();
  const denied = await setup(page, {}, ["campus.chat.use"]);
  await page.goto("/");
  await expect(page.getByTestId("go-messages")).toHaveCount(0);
  await page.goto("/messages");
  await expect(page.getByTestId("campus-messages-forbidden")).toContainText(
    "当前账号无查看消息权限",
  );
  await expect(page.getByTestId("campus-messages-loading")).toHaveCount(0);
  expect(denied.captures.campusListCalls).toEqual([]);
});

test("只读收件箱：标签/摘要、加载更多、详情弹窗不调接口、无已读与发送入口", async ({ page }) => {
  const mock = await setup(page, { campusPageSize: 2 });
  await page.goto("/messages");

  await expect(page.getByTestId("campus-message-item-campus-1")).toBeVisible();
  await expect(page.getByTestId("campus-message-item-campus-system")).toBeVisible();
  await expect(page.getByTestId("campus-message-item-campus-platform")).toHaveCount(0);
  await expect(page.getByTestId("campus-message-sender-campus-1")).toHaveText("管理员张");
  await expect(page.getByTestId("campus-message-sender-campus-system")).toHaveText("系统通知");
  await expect(page.getByTestId("campus-message-subject-campus-system")).toHaveText("审批进度");
  await expect(page.getByTestId("campus-messages-load-more")).toBeVisible();
  await expect(page.locator("body")).not.toContainText("未读");
  await expect(page.locator("body")).not.toContainText("已读");
  await expect(page.getByRole("button", { name: /发送|回复/ })).toHaveCount(0);

  expect(mock.captures.campusListCalls).toEqual(["/api/v1/campus/messages?limit=20"]);

  await page.getByTestId("campus-messages-load-more").click();
  await expect(page.getByTestId("campus-message-item-campus-platform")).toBeVisible();
  await expect(page.getByTestId("campus-message-sender-campus-platform")).toHaveText("平台通知");
  await expect(page.getByTestId("campus-messages-load-more")).toHaveCount(0);
  expect(mock.captures.campusListCalls).toEqual([
    "/api/v1/campus/messages?limit=20",
    "/api/v1/campus/messages?limit=20&cursor=2",
  ]);

  await page.getByTestId("campus-message-item-campus-1").click();
  const detail = page.getByTestId("campus-message-detail");
  await expect(detail).toBeVisible();
  await expect(detail.getByTestId("campus-message-detail-subject")).toHaveText("校内通知");
  await expect(detail.getByTestId("campus-message-detail-sender")).toContainText("管理员张");
  await expect(detail.getByTestId("campus-message-detail-content")).toContainText(
    "请查看校内通知正文",
  );
  await expect(detail).not.toContainText("未读");
  await expect(detail).not.toContainText("已读");
  // 详情直接展示已加载正文：不额外请求单条详情，也不调用已读/发送
  expect(mock.captures.campusListCalls).toHaveLength(2);
  expect(mock.captures.markReadCalls).toEqual([]);
  expect(mock.captures.sendCalls).toEqual([]);

  await detail.getByTestId("campus-message-detail-close").click();
  await expect(detail).toBeHidden();
  await page.getByTestId("campus-message-item-campus-system").click();
  await expect(detail.getByTestId("campus-message-detail-sender")).toContainText("系统通知");
  await expect(detail).not.toContainText("APPROVAL_APPROVED");
});

test("加载更多失败：保留已加载消息并显示底部重试，重试追加成功", async ({ page }) => {
  const mock = await setup(page, {
    campusPageSize: 2,
    campusFailRequests: [2],
  });
  await page.goto("/messages");
  await expect(page.getByTestId("campus-message-item-campus-1")).toBeVisible();
  await expect(page.getByTestId("campus-message-item-campus-system")).toBeVisible();

  await page.getByTestId("campus-messages-load-more").click();
  const bottomError = page.getByTestId("campus-messages-load-more-error");
  await expect(bottomError).toBeVisible();
  await expect(bottomError).toContainText("消息加载失败");
  await expect(page.getByTestId("campus-message-item-campus-1")).toBeVisible();
  await expect(page.getByTestId("campus-message-item-campus-system")).toBeVisible();
  await expect(page.getByTestId("campus-messages-load-more-retry")).toBeVisible();

  await page.getByTestId("campus-messages-load-more-retry").click();
  await expect(page.getByTestId("campus-message-item-campus-platform")).toBeVisible();
  await expect(bottomError).toHaveCount(0);
  await expect(page.getByTestId("campus-messages-load-more")).toHaveCount(0);
  expect(mock.captures.campusListCalls).toEqual([
    "/api/v1/campus/messages?limit=20",
    "/api/v1/campus/messages?limit=20&cursor=2",
    "/api/v1/campus/messages?limit=20&cursor=2",
  ]);
});

test("首屏加载失败可重试；空列表显示「暂无消息」", async ({ page }) => {
  const mock = await setup(page, { campusFailRequests: [1] });
  await page.goto("/messages");
  const error = page.getByTestId("campus-messages-error");
  await expect(error).toBeVisible();
  await expect(error).toContainText("消息加载失败");
  await page.getByTestId("campus-messages-retry").click();
  await expect(page.getByTestId("campus-message-item-campus-1")).toBeVisible();
  expect(mock.captures.campusListCalls).toHaveLength(2);

  await page.unrouteAll();
  await setup(page, { campus: [] });
  await page.goto("/messages");
  await expect(page.getByTestId("campus-messages-empty")).toHaveText("暂无消息");
  expect(FIXTURE_CAMPUS_MESSAGES.length).toBeGreaterThan(0);
});
