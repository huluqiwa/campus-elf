import { expect, test, type Page } from "@playwright/test";

import { mockAuth } from "./helpers/auth-mock";
import {
  FIXTURE_CANDIDATES,
  mockMessagesApi,
  type MessageMock,
  type MessageMockOptions,
} from "./helpers/message-mock";
import { mockOrgApi } from "./helpers/org-mock";

// M5-MSG-UI 管理端消息中心（接口 mock）：菜单/路由权限、双页签游标分页、失败横幅、
// 自动已读与失败重试、发件箱死信重发、发消息远程搜索/校验/幂等重试/成功切页签。

const FULL = ["school.message.view", "school.message.send", "school.message.read"];
const VIEW_ONLY = ["school.message.view"];

async function setup(
  page: Page,
  options: MessageMockOptions = {},
  permissions: string[] = FULL,
): Promise<MessageMock> {
  const mock = await mockMessagesApi(page, options);
  await mockAuth(page, { authenticated: true, user: { permissions } });
  await mockOrgApi(page);
  return mock;
}

async function openBox(page: Page, name: "收件箱" | "发件箱"): Promise<void> {
  await page.getByRole("tab", { name }).click();
}

async function pickReceiver(page: Page, dialog: ReturnType<Page["getByTestId"]>, name: string) {
  const select = dialog.getByTestId("message-send-receiver");
  await select.click();
  await page.locator(".el-select-dropdown__item:visible", { hasText: name }).first().click();
}

test("菜单与路由权限：有 view 权限可见菜单；无权限直连进 403 且不发列表请求", async ({ page }) => {
  await setup(page);
  await page.goto("/");
  await expect(page.getByRole("menuitem", { name: "消息中心" })).toBeVisible();
  await page.getByRole("menuitem", { name: "消息中心" }).click();
  await expect(page).toHaveURL(/\/messages$/);
  await expect(page.getByTestId("message-tabs")).toBeVisible();
  await expect(page.getByTestId("message-table").locator(".el-table__row")).toHaveCount(4);

  await page.unrouteAll();
  const denied = await setup(page, {}, ["school.personnel.view"]);
  await page.goto("/");
  await expect(page.getByRole("menuitem", { name: "消息中心" })).toHaveCount(0);
  await page.goto("/messages");
  await expect(page.getByText("你没有访问该页面的权限")).toBeVisible();
  expect(denied.captures.listUrls).toEqual([]);
});

test("双页签游标分页、状态保持、系统/平台/回退标签与空主题", async ({ page }) => {
  const mock = await setup(page, { bPageSize: 2 });
  await page.goto("/messages");

  await expect(page.getByTestId("message-page-info-inbox")).toContainText("第 1 页");
  await expect(page.getByTestId("message-table").locator(".el-table__row")).toHaveCount(2);
  await expect(page.getByTestId("message-sender-inbox-unread")).toHaveText("李老师");
  await expect(page.getByTestId("message-sender-inbox-system")).toHaveText("系统通知");
  await expect(page.getByTestId("message-read-status-inbox-unread")).toHaveText("未读");
  await expect(page.getByTestId("message-read-status-inbox-system")).toHaveText("已读");

  await page.getByTestId("message-next-inbox").click();
  await expect(page.getByTestId("message-page-info-inbox")).toContainText("第 2 页");
  await expect(page.getByTestId("message-table").locator(".el-table__row")).toHaveCount(2);
  await expect(page.getByTestId("message-sender-inbox-platform")).toHaveText("平台通知");
  await expect(page.getByTestId("message-sender-inbox-fallback")).toHaveText("用户 95000000");
  await expect(page.getByTestId("message-table")).toContainText("（无主题）");
  await expect(page.getByTestId("message-next-inbox")).toBeDisabled();
  await expect(page.getByTestId("message-prev-inbox")).toBeEnabled();

  await openBox(page, "发件箱");
  await expect(page.getByTestId("message-page-info-sent")).toContainText("第 1 页");
  await expect(page.getByTestId("message-table").locator(".el-table__row")).toHaveCount(2);
  await expect(page.getByTestId("message-counterpart-sent-pending")).toHaveText("李老师");
  await expect(page.getByTestId("message-delivery-sent-pending")).toHaveText("待发送");
  await expect(page.getByTestId("message-delivery-sent-dead")).toHaveText("发送失败");

  // 切回收件箱：保持第 2 页（重新读取当前页，位置不丢）
  await openBox(page, "收件箱");
  await expect(page.getByTestId("message-page-info-inbox")).toContainText("第 2 页");
  await expect(page.getByTestId("message-sender-inbox-platform")).toBeVisible();

  const urls = mock.captures.listUrls;
  expect(
    urls.some(
      (url) => url.includes("box=inbox") && url.includes("limit=20") && !url.includes("cursor="),
    ),
  ).toBe(true);
  expect(urls.some((url) => url.includes("box=inbox") && url.includes("cursor=2"))).toBe(true);
  expect(urls.some((url) => url.includes("box=sent") && url.includes("limit=20"))).toBe(true);
});

test("首屏加载失败显示加载失败空态而非暂无消息，重试成功恢复列表", async ({ page }) => {
  await setup(page, { inboxFailRequests: [1] });
  await page.goto("/messages");
  await expect(page.getByTestId("message-stale-alert")).toContainText("尚未成功加载过");
  await expect(page.getByTestId("message-table")).toContainText("加载失败，请点击重试");
  await expect(page.getByTestId("message-table")).not.toContainText("暂无消息");
  await expect(page.getByTestId("message-table").locator(".el-table__row")).toHaveCount(0);

  await page.getByTestId("message-stale-retry").click();
  await expect(page.getByTestId("message-stale-alert")).toHaveCount(0);
  await expect(page.getByTestId("message-table").locator(".el-table__row")).toHaveCount(4);
});

test("列表加载失败：保留旧行并显示「数据可能不是最新」横幅，重试恢复", async ({ page }) => {
  const mock = await setup(page, { bPageSize: 2, inboxFailRequests: [2] });
  await page.goto("/messages");
  await expect(page.getByTestId("message-table").locator(".el-table__row")).toHaveCount(2);

  await page.getByTestId("message-next-inbox").click();
  await expect(page.getByTestId("message-stale-alert")).toBeVisible();
  await expect(page.getByTestId("message-stale-alert")).toContainText("数据可能不是最新");
  await expect(page.getByTestId("message-page-info-inbox")).toContainText("第 1 页");
  await expect(page.getByTestId("message-table").locator(".el-table__row")).toHaveCount(2);
  await expect(page.getByTestId("message-sender-inbox-unread")).toBeVisible();

  await page.getByTestId("message-stale-retry").click();
  await expect(page.getByTestId("message-stale-alert")).toHaveCount(0);
  await expect(page.getByTestId("message-page-info-inbox")).toContainText("第 2 页");
  await expect(page.getByTestId("message-sender-inbox-platform")).toBeVisible();
  expect(mock.captures.listUrls.filter((url) => url.includes("box=inbox"))).toHaveLength(3);
});

test("收件箱打开未读自动已读并更新行；重复打开不重复请求", async ({ page }) => {
  const mock = await setup(page);
  await page.goto("/messages");

  await page.getByTestId("message-sender-inbox-unread").click();
  const drawer = page.getByTestId("message-detail-drawer");
  await expect(drawer).toBeVisible();
  await expect(drawer.getByTestId("message-detail-subject")).toContainText("校务通知");
  await expect(drawer.getByTestId("message-detail-content")).toContainText("请查看本周校务安排");
  await expect(drawer.getByTestId("message-detail-read-status")).toHaveText("已读");
  await expect.poll(() => mock.captures.markReadCalls).toEqual(["inbox-unread"]);
  await expect(page.getByTestId("message-read-status-inbox-unread")).toHaveText("已读");

  await drawer.getByTestId("message-detail-close").click();
  await expect(drawer).toBeHidden();
  await page.getByTestId("message-sender-inbox-unread").click();
  await expect(drawer.getByTestId("message-detail-read-status")).toHaveText("已读");
  await expect(drawer.getByTestId("message-read-retry")).toHaveCount(0);
  expect(mock.captures.markReadCalls).toEqual(["inbox-unread"]);
});

test("自动已读失败：保留未读并在详情手动重试成功", async ({ page }) => {
  const mock = await setup(page, {
    markReadFailure: { status: 500, code: "INTERNAL", message: "标记已读失败（mock）", times: 1 },
  });
  await page.goto("/messages");

  await page.getByTestId("message-sender-inbox-unread").click();
  const drawer = page.getByTestId("message-detail-drawer");
  await expect(drawer).toBeVisible();
  await expect(drawer.getByTestId("message-detail-read-status")).toHaveText("未读");
  await expect(drawer.getByTestId("message-read-error")).toContainText("标记已读失败（mock）");
  await expect(page.getByTestId("message-read-status-inbox-unread")).toHaveText("未读");

  await drawer.getByTestId("message-read-retry").click();
  await expect(drawer.getByTestId("message-detail-read-status")).toHaveText("已读");
  await expect(drawer.getByTestId("message-read-error")).toHaveCount(0);
  await expect(drawer.getByTestId("message-read-retry")).toHaveCount(0);
  await expect(page.getByTestId("message-read-status-inbox-unread")).toHaveText("已读");
  expect(mock.captures.markReadCalls).toEqual(["inbox-unread", "inbox-unread"]);
});

test("只有 view 权限：无发送按钮、打开未读不发已读请求且不显示重发按钮", async ({ page }) => {
  const mock = await setup(page, {}, VIEW_ONLY);
  await page.goto("/messages");
  await expect(page.getByTestId("message-send-open")).toHaveCount(0);

  await page.getByTestId("message-sender-inbox-unread").click();
  const drawer = page.getByTestId("message-detail-drawer");
  await expect(drawer.getByTestId("message-detail-read-status")).toHaveText("未读");
  await expect(drawer.getByTestId("message-read-retry")).toHaveCount(0);
  await expect(drawer.getByTestId("message-read-hint")).toBeVisible();
  await expect(page.getByTestId("message-read-status-inbox-unread")).toHaveText("未读");
  expect(mock.captures.markReadCalls).toEqual([]);
  await drawer.getByTestId("message-detail-close").click();

  await openBox(page, "发件箱");
  await page.getByTestId("message-counterpart-sent-dead").click();
  await expect(drawer.getByTestId("message-detail-delivery-status")).toHaveText("发送失败");
  await expect(drawer.getByTestId("message-dead-alert")).toBeVisible();
  await expect(drawer.getByTestId("message-resend")).toHaveCount(0);
});

test("发件箱死信重发：409 服务端文案且不误改状态，重试成功后详情与行就地更新", async ({ page }) => {
  const mock = await setup(page, {
    resendFailure: {
      status: 409,
      code: "MESSAGE_DELIVERY_NOT_DEAD",
      message: "服务端：投递状态已变化（mock）",
      times: 1,
    },
  });
  await page.goto("/messages");
  await openBox(page, "发件箱");

  await page.getByTestId("message-counterpart-sent-dead").click();
  const drawer = page.getByTestId("message-detail-drawer");
  await expect(drawer).toBeVisible();
  await expect(drawer.getByTestId("message-detail-delivery-status")).toHaveText("发送失败");
  await expect(drawer.getByTestId("message-detail-delivery-attempts")).toContainText("4 次");
  await expect(drawer.getByTestId("message-resend")).toBeVisible();

  await drawer.getByTestId("message-resend").click();
  await page.locator(".el-message-box").getByRole("button", { name: "重发" }).click();
  await expect(page.getByText("服务端：投递状态已变化（mock）").first()).toBeVisible();
  await expect(drawer.getByTestId("message-detail-delivery-status")).toHaveText("发送失败");
  await expect(page.getByTestId("message-delivery-sent-dead")).toHaveText("发送失败");
  await expect(drawer.getByTestId("message-resend")).toBeVisible();
  expect(mock.captures.resendCalls).toEqual([
    { messageId: "sent-dead", deliveryId: "delivery-dead" },
  ]);

  await drawer.getByTestId("message-resend").click();
  await page.locator(".el-message-box").getByRole("button", { name: "重发" }).click();
  await expect(drawer.getByTestId("message-detail-delivery-status")).toHaveText("待发送");
  await expect(drawer.getByTestId("message-detail-delivery-attempts")).toContainText("0 次");
  await expect(page.getByTestId("message-delivery-sent-dead")).toHaveText("待发送");
  await expect(drawer.getByTestId("message-resend")).toHaveCount(0);
  await expect(drawer.getByTestId("message-dead-alert")).toHaveCount(0);
  expect(mock.captures.resendCalls).toHaveLength(2);
});

test("发消息弹窗：远程搜索候选与空姓名回退、前端校验拦截不发请求", async ({ page }) => {
  const mock = await setup(page);
  await page.goto("/messages");
  await page.getByTestId("message-send-open").click();
  const dialog = page.getByTestId("message-send-dialog");
  await expect(dialog).toBeVisible();
  await expect.poll(() => mock.captures.recipientSearchCalls.length).toBeGreaterThan(0);

  await dialog.getByTestId("message-send-submit").click();
  await expect(dialog.getByTestId("message-send-error")).toHaveText("请选择收件人");
  expect(mock.captures.sendCalls).toEqual([]);

  const select = dialog.getByTestId("message-send-receiver");
  await select.click();
  await expect(
    page.locator(".el-select-dropdown__item:visible", { hasText: "李老师" }).first(),
  ).toBeVisible();
  await expect(
    page.locator(".el-select-dropdown__item:visible", { hasText: "用户 user-4" }).first(),
  ).toBeVisible();
  await select.locator("input").first().fill("李");
  await expect.poll(() => mock.captures.recipientSearchCalls.at(-1) ?? "").toContain("q=%E6%9D%8E");
  await page.locator(".el-select-dropdown__item:visible", { hasText: "李老师" }).first().click();

  await dialog.getByTestId("message-send-subject").fill("主".repeat(201));
  await dialog.getByTestId("message-send-content").fill(" 正文 ");
  await dialog.getByTestId("message-send-submit").click();
  await expect(dialog.getByTestId("message-send-error")).toHaveText("主题不能超过 200 个字符");
  expect(mock.captures.sendCalls).toEqual([]);

  await dialog.getByTestId("message-send-subject").fill("  ");
  await dialog.getByTestId("message-send-content").fill("   ");
  await dialog.getByTestId("message-send-submit").click();
  await expect(dialog.getByTestId("message-send-error")).toHaveText("请填写消息正文");
  expect(mock.captures.sendCalls).toEqual([]);
});

test("发送失败保留弹窗内容并用同一幂等键重试；成功后切发件箱刷新第 1 页；重开换新键", async ({
  page,
}) => {
  const mock = await setup(page, {
    sendFailure: {
      status: 500,
      code: "INTERNAL",
      message: "发送服务暂时不可用（mock）",
      times: 1,
    },
  });
  await page.goto("/messages");
  await page.getByTestId("message-send-open").click();
  const dialog = page.getByTestId("message-send-dialog");
  await expect(dialog).toBeVisible();
  await expect.poll(() => mock.captures.recipientSearchCalls.length).toBeGreaterThan(0);

  await pickReceiver(page, dialog, FIXTURE_CANDIDATES[0]?.display_name ?? "李老师");
  await dialog.getByTestId("message-send-subject").fill("  新通知  ");
  await dialog.getByTestId("message-send-content").fill("  消息正文内容  ");
  await dialog.getByTestId("message-send-submit").click();
  await expect(dialog.getByTestId("message-send-error")).toContainText(
    "发送服务暂时不可用（mock）",
  );
  await expect(dialog).toBeVisible();

  await dialog.getByTestId("message-send-submit").click();
  await expect(dialog).toBeHidden();
  await expect(page.getByTestId("message-page-info-sent")).toContainText("第 1 页");
  await expect(page.getByTestId("message-counterpart-sent-new-1")).toHaveText("李老师");
  await expect(page.getByTestId("message-table")).toContainText("新通知");
  await expect(page.getByTestId("message-delivery-sent-new-1")).toHaveText("待发送");

  expect(mock.captures.sendCalls).toHaveLength(2);
  const [first, second] = mock.captures.sendCalls;
  expect(first?.idempotencyKey).toMatch(/^msg-/);
  expect(second?.idempotencyKey).toBe(first?.idempotencyKey);
  expect(first?.body).toEqual({
    receiver_id: FIXTURE_CANDIDATES[0]?.id,
    subject: "新通知",
    content: "消息正文内容",
  });
  expect(mock.state.sent[0]?.id).toBe("sent-new-1");
  expect(mock.captures.listUrls.at(-1) ?? "").toContain("box=sent");

  // 关闭后重新打开：换新幂等键；再发一条成功
  await page.getByTestId("message-send-open").click();
  await expect(dialog).toBeVisible();
  await expect.poll(() => mock.captures.recipientSearchCalls.length).toBeGreaterThan(2);
  await pickReceiver(page, dialog, FIXTURE_CANDIDATES[0]?.display_name ?? "李老师");
  await dialog.getByTestId("message-send-subject").fill("第二条");
  await dialog.getByTestId("message-send-content").fill("第二次正文");
  await dialog.getByTestId("message-send-submit").click();
  await expect(dialog).toBeHidden();
  expect(mock.captures.sendCalls).toHaveLength(3);
  const third = mock.captures.sendCalls[2];
  expect(third?.idempotencyKey).toMatch(/^msg-/);
  expect(third?.idempotencyKey).not.toBe(first?.idempotencyKey);
  await expect(page.getByTestId("message-counterpart-sent-new-2")).toHaveText("李老师");
});

test("系统/平台消息详情展示对应发送方标签，不显示 template_code 或原始 UUID", async ({ page }) => {
  await setup(page);
  await page.goto("/messages");
  await page.getByTestId("message-sender-inbox-system").click();
  const drawer = page.getByTestId("message-detail-drawer");
  await expect(drawer.getByTestId("message-detail-sender")).toHaveText("系统通知");
  await expect(drawer.getByTestId("message-detail-channel")).toHaveText("系统通知");
  await expect(drawer.getByTestId("message-detail-content")).toContainText("您有新的审批待办");
  await expect(drawer).not.toContainText("APPROVAL_TODO");
  await drawer.getByTestId("message-detail-close").click();

  await page.getByTestId("message-sender-inbox-platform").click();
  await expect(drawer.getByTestId("message-detail-sender")).toHaveText("平台通知");
  await expect(drawer.getByTestId("message-detail-subject")).toHaveText("（无主题）");
  await expect(drawer).not.toContainText("platform-1");
});
