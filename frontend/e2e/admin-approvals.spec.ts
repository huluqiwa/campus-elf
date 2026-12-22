import { expect, test, type Page } from "@playwright/test";

import { mockAuth } from "./helpers/auth-mock";
import {
  FIXTURE_APPROVAL_REQUESTS,
  FIXTURE_CC_CANDIDATES,
  SELF,
  approvalPayload,
  approvalRequest,
  leaveApprovalPayload,
  mockApprovalsApi,
  terminationApprovalPayload,
} from "./helpers/approval-mock";

// M3 KB-02B 审批中心（接口 mock）：待办/已办、游标翻页、详情抽屉（快照/步骤/留痕）、
// 通过/驳回/撤销、自批 403、缺码门禁、路由守卫。
// mock 的判据是手抄后端的（见 approval-mock.ts 的函数名锚点注释）——TD-253 的已知缺口，收口靠 TD-292。

const TODO_ONLY = ["school.approval.todo"];
const TODO_AND_APPROVE = ["school.approval.todo", "school.kb.approval"];
/** 审批人 + 提交/撤销自助（超管或被显式授权的完整形态）。 */
const ALL = ["school.approval.todo", "school.kb.approval", "school.kb.upload"];

const PENDING_OTHER = FIXTURE_APPROVAL_REQUESTS[0]?.id ?? "";
const PENDING_SELF = FIXTURE_APPROVAL_REQUESTS[1]?.id ?? "";
const LEAVE_PENDING = "90000000-0000-0000-0000-000000000010";
const LEAVE_ONLY = ["school.approval.todo", "school.approval.leave"];

function leaveRequest() {
  return approvalRequest({
    id: LEAVE_PENDING,
    type_code: "LEAVE",
    title: "张三 请假申请（2天）",
    submitter_id: "95000000-0000-0000-0000-000000000009",
    document_version_id: null,
    payload: leaveApprovalPayload(),
  });
}

async function confirmMessageBox(page: Page): Promise<void> {
  await page.locator(".el-message-box").getByRole("button", { name: "OK" }).click();
}

/** 打开某一行详情（抽屉以「提交时版本快照」渲染为打开信号）。 */
async function openRow(page: Page, requestId: string): Promise<void> {
  await page.getByTestId(`approval-row-${requestId}`).click();
  await expect(page.getByTestId("approval-drawer")).toBeVisible();
  await expect(page.getByTestId("approval-snapshot")).toBeVisible();
}

test("菜单与待办列表：两条 PENDING、状态标签、未知类型不出现", async ({ page }) => {
  await mockApprovalsApi(page);
  await mockAuth(page, { authenticated: true, user: { permissions: ALL } });

  await page.goto("/");
  await expect(page.getByRole("menuitem", { name: "审批中心" })).toBeVisible();

  await page.goto("/approvals");
  await expect(page.getByTestId("approval-table")).toBeVisible();
  await expect(page.getByTestId("approval-table").locator(".el-table__row")).toHaveCount(2);
  await expect(page.getByTestId("approval-table")).toContainText("待审批");
  await expect(page.getByTestId("approval-table")).toContainText("校园安全手册");
  await expect(page.getByTestId("approval-table")).toContainText("开发样例");
});

test("已办 tab：自己的提交与历史决定都在；切回待办状态保持", async ({ page }) => {
  await mockApprovalsApi(page);
  await mockAuth(page, { authenticated: true, user: { permissions: ALL } });

  await page.goto("/approvals");
  await expect(page.getByTestId("approval-page-info-todo")).toContainText("第 1 页");

  await page.getByRole("tab", { name: "已办" }).click();
  await expect(page.getByTestId("approval-page-info-done")).toContainText("第 1 页");
  const doneRows = page.getByTestId("approval-table").locator(".el-table__row");
  // 已办 = 与本人有过任何动作往来的单：0002 自己提交、0003 自己批的、0004 自己驳的、0005 自己撤的
  await expect(doneRows).toHaveCount(4);
  await expect(page.getByTestId("approval-table")).toContainText("已通过");
  await expect(page.getByTestId("approval-table")).toContainText("已驳回");
  await expect(page.getByTestId("approval-table")).toContainText("已撤销");

  // 切回待办：两条 PENDING 原样在（切换是重取，不是丢状态）
  await page.getByRole("tab", { name: "待办" }).click();
  await expect(page.getByTestId("approval-table").locator(".el-table__row")).toHaveCount(2);
});

test("游标翻页：填满一页才有下一页，下一页带的是服务端回的游标", async ({ page }) => {
  const many = Array.from({ length: 25 }, (_, index) =>
    approvalRequest({
      id: `91000000-0000-0000-0000-${String(index).padStart(12, "0")}`,
      title: `待办样例 ${index}`,
      submitter_id: "95000000-0000-0000-0000-000000000009",
      payload: approvalPayload(),
    }),
  );
  await mockApprovalsApi(page, { requests: many });
  await mockAuth(page, { authenticated: true, user: { permissions: ALL } });

  await page.goto("/approvals");
  await expect(page.getByTestId("approval-table").locator(".el-table__row")).toHaveCount(20);
  await expect(page.getByTestId("approval-next-todo")).toBeEnabled();

  await page.getByTestId("approval-next-todo").click();
  await expect(page.getByTestId("approval-page-info-todo")).toContainText("第 2 页");
  await expect(page.getByTestId("approval-table").locator(".el-table__row")).toHaveCount(5);
  await expect(page.getByTestId("approval-next-todo")).toBeDisabled();
  await expect(page.getByTestId("approval-prev-todo")).toBeEnabled();
});

test("详情抽屉：状态、快照、步骤与动作留痕逐项可见", async ({ page }) => {
  await mockApprovalsApi(page);
  await mockAuth(page, { authenticated: true, user: { permissions: ALL } });

  await page.goto("/approvals");
  await openRow(page, PENDING_OTHER);

  const drawer = page.getByTestId("approval-drawer");
  await expect(drawer.getByTestId("approval-status")).toContainText("待审批");
  await expect(drawer.getByTestId("approval-snapshot")).toContainText("校园安全手册");
  await expect(drawer.getByTestId("approval-snapshot")).toContainText("校园安全手册.pdf");
  await expect(drawer.getByTestId("approval-snapshot")).toContainText("ClamAV");
  await expect(drawer.getByTestId("approval-steps")).toContainText("第 1 步");
  await expect(drawer.getByTestId("approval-actions")).toContainText("提交");
});

test("通过：一次确认后单据出待办、入已办、抽屉状态刷新", async ({ page }) => {
  const mock = await mockApprovalsApi(page);
  await mockAuth(page, { authenticated: true, user: { permissions: TODO_AND_APPROVE } });

  await page.goto("/approvals");
  await openRow(page, PENDING_OTHER);

  await page.getByTestId("approval-approve").click();
  await confirmMessageBox(page);

  await expect(page.getByTestId("approval-drawer").getByTestId("approval-status")).toContainText(
    "已通过",
  );
  expect(mock.captures.decideCalls).toEqual([{ id: PENDING_OTHER, action: "approve", body: {} }]);

  // 关抽屉后：待办少一条（changed 触发当前页重读）
  await page.getByTestId("approval-drawer-close").click();
  await expect(page.getByTestId("approval-table").locator(".el-table__row")).toHaveCount(1);
});

test("驳回：空理由前端拦截不发请求；有理由后单据 REJECTED 且理由可见", async ({ page }) => {
  const mock = await mockApprovalsApi(page);
  await mockAuth(page, { authenticated: true, user: { permissions: TODO_AND_APPROVE } });

  await page.goto("/approvals");
  await openRow(page, PENDING_OTHER);

  await page.getByTestId("approval-reject-reason-input").fill("   ");
  await page.getByTestId("approval-reject").click();
  await expect(page.getByText("驳回必须填写理由")).toBeVisible();
  expect(mock.captures.decideCalls).toHaveLength(0);

  await page.getByTestId("approval-reject-reason-input").fill("内容与学校口径不符，退回重写");
  await page.getByTestId("approval-reject").click();

  const drawer = page.getByTestId("approval-drawer");
  await expect(drawer.getByTestId("approval-status")).toContainText("已驳回");
  await expect(drawer.getByTestId("approval-reject-reason")).toContainText(
    "内容与学校口径不符，退回重写",
  );
  expect(mock.captures.decideCalls).toEqual([
    {
      id: PENDING_OTHER,
      action: "reject",
      body: { reason: "内容与学校口径不符，退回重写" },
    },
  ]);
});

test("自批：审批自己提交的单 → 后端 403 toast，单据与版本原状", async ({ page }) => {
  const mock = await mockApprovalsApi(page);
  await mockAuth(page, { authenticated: true, user: { permissions: TODO_AND_APPROVE } });

  await page.goto("/approvals");
  await openRow(page, PENDING_SELF);

  await page.getByTestId("approval-approve").click();
  await confirmMessageBox(page);

  // 服务端文案进 toast（403 由全局回调提示一次，TD-258）；抽屉状态不变
  await expect(page.getByText("提交人或上传者不能审批该文档版本（无例外通道）")).toBeVisible();
  await expect(page.getByTestId("approval-drawer").getByTestId("approval-status")).toContainText(
    "待审批",
  );
  const decided = mock.captures.decideCalls.filter((call) => call.id === PENDING_SELF);
  expect(decided).toHaveLength(1);
  // mock 的库内状态也没动（自批判据在 mutate 之前）
  const selfRequest = mock.state.requests.find((item) => item.id === PENDING_SELF);
  expect(selfRequest?.status).toBe("PENDING");
});

test("撤销：提交人在已办看到自己的单并撤销成功；非提交人不见撤销按钮", async ({ page }) => {
  const mock = await mockApprovalsApi(page);
  await mockAuth(page, { authenticated: true, user: { permissions: ALL } });

  await page.goto("/approvals");
  await page.getByRole("tab", { name: "已办" }).click();
  await expect(page.getByTestId("approval-table").locator(".el-table__row")).toHaveCount(4);

  // 自己提交的 0002：抽屉里给撤销
  await openRow(page, PENDING_SELF);
  await page.getByTestId("approval-cancel").click();
  await confirmMessageBox(page);
  await expect(page.getByTestId("approval-drawer").getByTestId("approval-status")).toContainText(
    "已撤销",
  );
  expect(mock.captures.cancelIds).toEqual([PENDING_SELF]);
  await page.getByTestId("approval-drawer-close").click();

  // 他人提交的 0001（在待办里）：没有撤销按钮，只有通过/驳回
  await page.getByRole("tab", { name: "待办" }).click();
  await openRow(page, PENDING_OTHER);
  await expect(page.getByTestId("approval-cancel")).toHaveCount(0);
  await expect(page.getByTestId("approval-approve")).toBeVisible();
});

test("只有 todo 码：通过/驳回/撤销控件全部不出现，给缺码提示", async ({ page }) => {
  await mockApprovalsApi(page);
  await mockAuth(page, { authenticated: true, user: { permissions: TODO_ONLY } });

  await page.goto("/approvals");
  await openRow(page, PENDING_OTHER);

  await expect(page.getByTestId("approval-approve")).toHaveCount(0);
  await expect(page.getByTestId("approval-reject")).toHaveCount(0);
  await expect(page.getByTestId("approval-cancel")).toHaveCount(0);
  await expect(page.getByTestId("approval-decide-hint")).toContainText("知识库审批");
});

test("缺 todo 码：菜单不出现，直连 /approvals → 403 页", async ({ page }) => {
  await mockApprovalsApi(page);
  await mockAuth(page, { authenticated: true, user: { permissions: ["school.kb.view"] } });

  await page.goto("/");
  await expect(page.getByRole("menuitem", { name: "审批中心" })).toHaveCount(0);

  await page.goto("/approvals");
  await expect(page.getByText("你没有访问该页面的权限")).toBeVisible();
});

test("列表失败：保留旧行 + 「数据可能不是最新」横幅 + 重试成功后横幅消失", async ({ page }) => {
  await mockApprovalsApi(page, { listFailOnRequest: 2 });
  await mockAuth(page, { authenticated: true, user: { permissions: ALL } });

  await page.goto("/approvals");
  await expect(page.getByTestId("approval-table").locator(".el-table__row")).toHaveCount(2);

  // 第二次加载（切到已办）失败：保留空列表但挂横幅
  await page.getByRole("tab", { name: "已办" }).click();
  await expect(page.getByTestId("approval-stale-alert")).toBeVisible();
  await expect(page.getByTestId("approval-stale-alert")).toContainText("数据可能不是最新");

  await page.getByTestId("approval-stale-retry").click();
  await expect(page.getByTestId("approval-stale-alert")).toBeHidden();
  await expect(page.getByTestId("approval-table").locator(".el-table__row")).toHaveCount(4);
});

test("详情 404：提示一次、关抽屉并触发列表刷新", async ({ page }) => {
  const mock = await mockApprovalsApi(page, { detailMissingIds: [PENDING_OTHER] });
  await mockAuth(page, { authenticated: true, user: { permissions: ALL } });

  await page.goto("/approvals");
  const table = page.getByTestId("approval-table");
  await expect(table.locator(".el-table__row")).toHaveCount(2);
  expect(mock.captures.detailIds).toHaveLength(0);

  await page.getByTestId(`approval-row-${PENDING_OTHER}`).click();
  await expect(page.getByText("审批单不存在或已不可见，列表已刷新")).toBeVisible();
  await expect(page.getByTestId("approval-drawer")).toBeHidden();
  expect(mock.captures.detailIds).toHaveLength(1);
  // changed 触发列表重读（重读后该单仍在 mock 的 todo 里，行数不变，但刷新请求确实发生）
  await expect(table.locator(".el-table__row")).toHaveCount(2);
  expect(mock.captures.listUrls).toHaveLength(2);
});

test("409 已被他人处理：toast 服务端文案 + 抽屉刷新为最新状态；该单不入我的已办", async ({
  page,
}) => {
  const mock = await mockApprovalsApi(page);
  await mockAuth(page, { authenticated: true, user: { permissions: TODO_AND_APPROVE } });

  await page.goto("/approvals");
  await openRow(page, PENDING_OTHER);

  // 在抽屉打开期间，另一审批人把单处理掉（直接改 mock 的服务端状态）
  const target = mock.state.requests.find((item) => item.id === PENDING_OTHER);
  if (target) {
    target.status = "APPROVED";
    target.result = "approve";
    target.completed_at = "2026-11-07T09:00:00Z";
  }

  await page.getByTestId("approval-approve").click();
  await confirmMessageBox(page);

  // 409 的服务端文案进 toast；抽屉重读后的 hint 会同时含同前缀文案 → 取 first 防 strict 撞车
  await expect(page.getByText("该审批单已有最终结论").first()).toBeVisible();
  await expect(page.getByTestId("approval-drawer").getByTestId("approval-status")).toContainText(
    "已通过",
  );

  // 关抽屉后待办少一条（changed 重读当前页）
  await page.getByTestId("approval-drawer-close").click();
  await expect(page.getByTestId("approval-table").locator(".el-table__row")).toHaveCount(1);
  // 已办按「本人的动作往来」过滤：处理人是**另一名**审批人，这张单不出现在我的已办
  await page.getByRole("tab", { name: "已办" }).click();
  await expect(page.getByTestId("approval-table").locator(".el-table__row")).toHaveCount(4);
  await expect(page.getByTestId(`approval-row-${PENDING_OTHER}`)).toHaveCount(0);
});

test("请假审批：只持请假审批码可看请假详情并通过；KB 单提示缺知识库审批", async ({ page }) => {
  const mock = await mockApprovalsApi(page, {
    requests: [leaveRequest(), approvalRequest()],
  });
  await mockAuth(page, { authenticated: true, user: { permissions: LEAVE_ONLY } });

  await page.goto("/approvals");
  const table = page.getByTestId("approval-table");
  await expect(table.locator(".el-table__row")).toHaveCount(2);
  await expect(table).toContainText("请假申请");
  await expect(table).toContainText("张三 请假申请（2天）");

  await page.getByTestId(`approval-row-${LEAVE_PENDING}`).click();
  const drawer = page.getByTestId("approval-drawer");
  await expect(drawer).toBeVisible();
  const leaveSnapshot = drawer.getByTestId("approval-leave-snapshot");
  await expect(leaveSnapshot).toBeVisible();
  await expect(leaveSnapshot).toContainText("张三");
  await expect(leaveSnapshot).toContainText("2026001");
  await expect(leaveSnapshot).toContainText("高一(1)班");
  await expect(leaveSnapshot).toContainText("2026-12-20 至 2026-12-21");
  await expect(leaveSnapshot).toContainText("2 天");
  await expect(drawer.getByTestId("approval-snapshot")).toHaveCount(0);
  await expect(drawer.getByTestId("approval-leave-cancel-hint")).toContainText("C 端撤回");
  await expect(drawer.getByTestId("approval-cancel")).toHaveCount(0);
  await expect(drawer.getByTestId("approval-approve")).toBeVisible();
  await expect(drawer.getByTestId("approval-reject")).toBeVisible();

  await drawer.getByTestId("approval-approve").click();
  await expect(page.locator(".el-message-box")).toContainText("请假申请生效");
  await confirmMessageBox(page);
  await expect(drawer.getByTestId("approval-status")).toContainText("已通过");
  expect(mock.captures.decideCalls).toEqual([{ id: LEAVE_PENDING, action: "approve", body: {} }]);

  await drawer.getByTestId("approval-drawer-close").click();
  await expect(table.locator(".el-table__row")).toHaveCount(1);
  await page.getByTestId(`approval-row-${PENDING_OTHER}`).click();
  await expect(page.getByTestId("approval-decide-hint")).toContainText("知识库审批");
  await expect(page.getByTestId("approval-approve")).toHaveCount(0);
});

test("请假审批：只持待办码时不给通过/驳回并提示缺请假审批权限", async ({ page }) => {
  await mockApprovalsApi(page, { requests: [leaveRequest()] });
  await mockAuth(page, { authenticated: true, user: { permissions: TODO_ONLY } });

  await page.goto("/approvals");
  await page.getByTestId(`approval-row-${LEAVE_PENDING}`).click();
  const drawer = page.getByTestId("approval-drawer");
  await expect(drawer.getByTestId("approval-leave-snapshot")).toBeVisible();
  await expect(drawer.getByTestId("approval-decide-hint")).toContainText("请假审批");
  await expect(drawer.getByTestId("approval-approve")).toHaveCount(0);
  await expect(drawer.getByTestId("approval-reject")).toHaveCount(0);
  await expect(drawer.getByTestId("approval-cancel")).toHaveCount(0);
});

test("三页签与筛选：抄送列表、类型/状态筛选透传、筛选变更重置游标回第 1 页", async ({ page }) => {
  const many = Array.from({ length: 25 }, (_, index) =>
    approvalRequest({
      id: `93000000-0000-0000-0000-${String(index).padStart(12, "0")}`,
      title: `抄送样例 ${index}`,
      submitter_id: "95000000-0000-0000-0000-000000000009",
      payload: approvalPayload(),
    }),
  );
  const ccRecipients = Object.fromEntries(
    many.map((item) => [
      item.id,
      [
        {
          id: `cc000000-0000-0000-0000-${item.id.slice(-12)}`,
          user_id: SELF,
          added_by: "95000000-0000-0000-0000-000000000009",
          created_at: "2026-11-06T10:05:00Z",
          display_name: "当前用户",
        },
      ],
    ]),
  );
  const mock = await mockApprovalsApi(page, {
    requests: [...many, ...FIXTURE_APPROVAL_REQUESTS],
    ccRecipients,
  });
  await mockAuth(page, { authenticated: true, user: { permissions: ALL } });

  await page.goto("/approvals");
  await expect(page.getByTestId("approval-filter-status-todo")).toHaveCount(0);

  await page.getByRole("tab", { name: "抄送" }).click();
  await expect(page.getByTestId("approval-page-info-cc")).toContainText("第 1 页");
  await expect(page.getByTestId("approval-table").locator(".el-table__row")).toHaveCount(20);
  await page.getByTestId("approval-next-cc").click();
  await expect(page.getByTestId("approval-page-info-cc")).toContainText("第 2 页");

  await page.getByTestId("approval-filter-type-cc").click();
  await page.locator(".el-select-dropdown__item:visible", { hasText: "请假申请" }).first().click();
  await expect(page.getByTestId("approval-page-info-cc")).toContainText("第 1 页");
  await expect(page.getByTestId("approval-table").locator(".el-table__row")).toHaveCount(0);
  const filteredUrl = mock.captures.listUrls.at(-1) ?? "";
  expect(filteredUrl).toContain("type_code=LEAVE");
  expect(filteredUrl).not.toContain("cursor=");

  // 已办：状态筛选只允许三个终态；筛选后列表只剩驳回单
  await page.getByRole("tab", { name: "已办" }).click();
  await expect(page.getByTestId("approval-filter-status-done")).toBeVisible();
  await page.getByTestId("approval-filter-status-done").click();
  await page.locator(".el-select-dropdown__item:visible", { hasText: "已驳回" }).first().click();
  await expect(page.getByTestId("approval-table").locator(".el-table__row")).toHaveCount(1);
  await expect(page.getByTestId("approval-table")).toContainText("可疑附件");
  expect(mock.captures.listUrls.at(-1) ?? "").toContain("status=REJECTED");
});

test("抄送设置：远程搜索候选、保存 {user_ids}、姓名回显与详情刷新", async ({ page }) => {
  const mock = await mockApprovalsApi(page);
  await mockAuth(page, { authenticated: true, user: { permissions: ALL } });

  await page.goto("/approvals");
  await openRow(page, PENDING_OTHER);
  const drawer = page.getByTestId("approval-drawer");
  await expect(drawer.getByTestId("approval-cc-empty")).toContainText("暂无抄送人");
  await expect(drawer.getByTestId("approval-step-reminded")).toHaveCount(0);
  await expect(drawer.getByTestId("approval-timeout-hint")).toContainText("不会自动过期");

  await drawer.getByTestId("approval-cc-edit").click();
  const dialog = page.getByTestId("approval-cc-dialog");
  await expect(dialog).toBeVisible();
  await expect.poll(() => mock.captures.candidateUrls.length).toBeGreaterThan(0);

  const select = dialog.getByTestId("approval-cc-select");
  await select.click();
  await select.locator("input").first().fill("李");
  await expect.poll(() => mock.captures.candidateUrls.at(-1) ?? "").toContain("q=%E6%9D%8E");
  await page
    .locator(".el-select-dropdown__item:visible", {
      hasText: FIXTURE_CC_CANDIDATES[0]?.display_name ?? "",
    })
    .first()
    .click();
  await dialog.locator(".el-dialog__header").click();
  await dialog.getByTestId("approval-cc-save").click();

  await expect(dialog).toBeHidden();
  expect(mock.captures.ccReplaceCalls).toEqual([
    {
      id: PENDING_OTHER,
      body: { user_ids: [FIXTURE_CC_CANDIDATES[0]?.id] },
    },
  ]);
  await expect(drawer.getByTestId("approval-cc-item")).toContainText("李老师");
});

test("详情：终态只读、抄送人姓名空值回退短 ID、超时催办/升级标签", async ({ page }) => {
  const approved = approvalRequest({
    id: "94000000-0000-0000-0000-000000000001",
    title: "知识库文档审批：终态抄送样例",
    status: "APPROVED",
    result: "approve",
    completed_at: "2026-11-07T12:00:00Z",
  });
  const pending = approvalRequest({ id: "94000000-0000-0000-0000-000000000002" });
  const mock = await mockApprovalsApi(page, {
    requests: [approved, pending],
    ccRecipients: {
      [approved.id]: [
        {
          id: "cc-orphan",
          user_id: "95000000-0000-0000-0000-000000000999",
          added_by: "95000000-0000-0000-0000-000000000009",
          created_at: "2026-11-06T10:05:00Z",
          display_name: null,
        },
      ],
    },
    stepsById: {
      [pending.id]: [
        {
          reminded_at: "2026-11-07T08:00:00Z",
          escalated_at: "2026-11-08T08:00:00Z",
        },
      ],
    },
  });
  await mockAuth(page, { authenticated: true, user: { permissions: ALL } });

  await page.goto("/approvals");
  await page.getByRole("tab", { name: "已办" }).click();
  await page.getByTestId(`approval-row-${approved.id}`).click();
  const drawer = page.getByTestId("approval-drawer");
  await expect(drawer.getByTestId("approval-status")).toContainText("已通过");
  await expect(drawer.getByTestId("approval-cc-item")).toContainText("用户 000999");
  await expect(drawer.getByTestId("approval-cc-edit")).toHaveCount(0);
  await drawer.getByTestId("approval-drawer-close").click();

  await page.getByRole("tab", { name: "待办" }).click();
  await page.getByTestId(`approval-row-${pending.id}`).click();
  await expect(drawer.getByTestId("approval-step-reminded")).toContainText("已催办");
  await expect(drawer.getByTestId("approval-step-escalated")).toContainText("已升级");
  const detailCallsBefore = mock.captures.detailIds.length;
  expect(detailCallsBefore).toBeGreaterThanOrEqual(2);
});

test("抄送入口按后端 can_edit_cc：LEAVE 非本单指定审批人不显示编辑按钮", async ({ page }) => {
  const nonAssigned = approvalRequest({
    id: "95000000-0000-0000-0000-000000000101",
    type_code: "LEAVE",
    title: "李四 请假申请（1天）",
    submitter_id: "95000000-0000-0000-0000-000000000009",
    document_version_id: null,
    leave_request_id: "80000000-0000-0000-0000-000000000101",
    payload: leaveApprovalPayload({
      approver_id: "95000000-0000-0000-0000-000000000001",
    }),
  });
  await mockApprovalsApi(page, { requests: [nonAssigned] });
  await mockAuth(page, { authenticated: true, user: { permissions: LEAVE_ONLY } });

  await page.goto("/approvals");
  await page.getByTestId(`approval-row-${nonAssigned.id}`).click();
  const drawer = page.getByTestId("approval-drawer");
  await expect(drawer.getByTestId("approval-leave-snapshot")).toBeVisible();
  await expect(drawer.getByTestId("approval-cc-edit")).toHaveCount(0);
});

test("抄送保存 422：服务端 message 提示、重读详情、弹窗保留且本地抄送不被污染", async ({
  page,
}) => {
  const mock = await mockApprovalsApi(page, {
    ccReplaceFailure: {
      status: 422,
      code: "APPROVAL_CC_RECIPIENT_INVALID",
      message: "不能把提交人加为抄送人",
    },
  });
  await mockAuth(page, { authenticated: true, user: { permissions: ALL } });

  await page.goto("/approvals");
  await openRow(page, PENDING_OTHER);
  const drawer = page.getByTestId("approval-drawer");
  await drawer.getByTestId("approval-cc-edit").click();
  const dialog = page.getByTestId("approval-cc-dialog");
  await expect(dialog).toBeVisible();
  const select = dialog.getByTestId("approval-cc-select");
  await select.click();
  await expect.poll(() => mock.captures.candidateUrls.length).toBeGreaterThan(0);
  await page.locator(".el-select-dropdown__item:visible", { hasText: "李老师" }).first().click();
  await dialog.locator(".el-dialog__header").click();
  const detailCount = mock.captures.detailIds.length;
  await dialog.getByTestId("approval-cc-save").click();

  await expect(page.getByText("不能把提交人加为抄送人").first()).toBeVisible();
  await expect(dialog).toBeVisible();
  await expect.poll(() => mock.captures.detailIds.length).toBeGreaterThan(detailCount);
  await expect(drawer.getByTestId("approval-cc-empty")).toBeVisible();
  await dialog.getByTestId("approval-cc-cancel").click();
  await expect(dialog).toBeHidden();
  await expect(drawer.getByTestId("approval-cc-item")).toHaveCount(0);
});

test("抄送保存 409：提示后关闭弹窗并刷新为终态，编辑入口消失", async ({ page }) => {
  const mock = await mockApprovalsApi(page, {
    ccReplaceFailure: {
      status: 409,
      code: "APPROVAL_ALREADY_DECIDED",
      message: "该审批单已有最终结论",
    },
  });
  await mockAuth(page, { authenticated: true, user: { permissions: ALL } });

  await page.goto("/approvals");
  await openRow(page, PENDING_OTHER);
  const drawer = page.getByTestId("approval-drawer");
  await drawer.getByTestId("approval-cc-edit").click();
  const dialog = page.getByTestId("approval-cc-dialog");
  await expect(dialog).toBeVisible();
  const select = dialog.getByTestId("approval-cc-select");
  await select.click();
  await expect.poll(() => mock.captures.candidateUrls.length).toBeGreaterThan(0);
  await page.locator(".el-select-dropdown__item:visible", { hasText: "李老师" }).first().click();
  await dialog.locator(".el-dialog__header").click();

  const target = mock.state.requests.find((item) => item.id === PENDING_OTHER);
  if (target) {
    target.status = "APPROVED";
    target.result = "approve";
    target.completed_at = "2026-11-07T09:00:00Z";
  }
  await dialog.getByTestId("approval-cc-save").click();

  await expect(page.getByText("该审批单已有最终结论").first()).toBeVisible();
  await expect(dialog).toBeHidden();
  await expect(drawer.getByTestId("approval-status")).toContainText("已通过");
  await expect(drawer.getByTestId("approval-cc-edit")).toHaveCount(0);
  await expect(drawer.getByTestId("approval-cc-item")).toHaveCount(0);
});

test("抄送保存 403：沿用全局服务端 message 提示并重读详情，本地状态不被污染", async ({ page }) => {
  const mock = await mockApprovalsApi(page, {
    ccReplaceFailure: {
      status: 403,
      code: "APPROVAL_CC_FORBIDDEN",
      message: "仅提交人或该类型审批人可设置抄送",
    },
  });
  await mockAuth(page, { authenticated: true, user: { permissions: ALL } });

  await page.goto("/approvals");
  await openRow(page, PENDING_OTHER);
  const drawer = page.getByTestId("approval-drawer");
  await drawer.getByTestId("approval-cc-edit").click();
  const dialog = page.getByTestId("approval-cc-dialog");
  await expect(dialog).toBeVisible();
  const select = dialog.getByTestId("approval-cc-select");
  await select.click();
  await expect.poll(() => mock.captures.candidateUrls.length).toBeGreaterThan(0);
  await page.locator(".el-select-dropdown__item:visible", { hasText: "李老师" }).first().click();
  await dialog.locator(".el-dialog__header").click();
  const detailCount = mock.captures.detailIds.length;
  await dialog.getByTestId("approval-cc-save").click();

  await expect(page.getByText("仅提交人或该类型审批人可设置抄送").first()).toBeVisible();
  await expect.poll(() => mock.captures.detailIds.length).toBeGreaterThan(detailCount);
  expect(mock.captures.ccReplaceCalls).toHaveLength(1);
  await expect(drawer.getByTestId("approval-cc-item")).toHaveCount(0);
});

const TERMINATION_PENDING = "90000000-0000-0000-0000-000000000030";
const TERMINATION_APPROVAL_ONLY = ["school.approval.todo", "school.approval.account_termination"];

function terminationRequest() {
  return approvalRequest({
    id: TERMINATION_PENDING,
    type_code: "ACCOUNT_TERMINATION",
    title: "账号删除/撤权审批：李同学",
    submitter_id: "95000000-0000-0000-0000-000000000009",
    document_version_id: null,
    account_termination_request_id: "term-1",
    payload: terminationApprovalPayload(),
  });
}

test("账号删除/撤权审批：持专用审批码可见摘要/警示并通过（确认含强制退出与 5 天保留期）", async ({
  page,
}) => {
  const mock = await mockApprovalsApi(page, { requests: [terminationRequest()] });
  await mockAuth(page, {
    authenticated: true,
    user: { permissions: TERMINATION_APPROVAL_ONLY },
  });

  await page.goto("/approvals");
  await page.getByTestId(`approval-row-${TERMINATION_PENDING}`).click();
  const drawer = page.getByTestId("approval-drawer");
  const snapshot = drawer.getByTestId("approval-termination-snapshot");
  await expect(snapshot).toBeVisible();
  await expect(snapshot.getByTestId("approval-termination-subject")).toHaveText("李同学");
  await expect(snapshot.getByTestId("approval-termination-initiator")).toHaveText("管理员发起");
  await expect(snapshot.getByTestId("approval-termination-reason")).toHaveText("违规撤权");
  await expect(snapshot.getByTestId("approval-termination-warning")).toContainText(
    "5 天只读保留期",
  );
  await expect(snapshot).not.toContainText("2026001");
  await expect(drawer.getByTestId("approval-approve")).toBeVisible();

  await drawer.getByTestId("approval-approve").click();
  const box = page.locator(".el-message-box");
  await expect(box).toContainText("强制退出");
  await expect(box).toContainText("5 天只读保留期");
  await expect(box).toContainText("不能再撤销");
  await confirmMessageBox(page);

  await expect(drawer.getByTestId("approval-status")).toContainText("已通过");
  expect(mock.captures.decideCalls).toEqual([
    { id: TERMINATION_PENDING, action: "approve", body: {} },
  ]);
});

test("账号删除/撤权审批：只持待办码时不给通过/驳回并提示缺专用审批权限", async ({ page }) => {
  await mockApprovalsApi(page, { requests: [terminationRequest()] });
  await mockAuth(page, { authenticated: true, user: { permissions: TODO_ONLY } });

  await page.goto("/approvals");
  await page.getByTestId(`approval-row-${TERMINATION_PENDING}`).click();
  const drawer = page.getByTestId("approval-drawer");
  await expect(drawer.getByTestId("approval-termination-snapshot")).toBeVisible();
  await expect(drawer.getByTestId("approval-decide-hint")).toContainText("账号删除/撤权审批");
  await expect(drawer.getByTestId("approval-approve")).toHaveCount(0);
  await expect(drawer.getByTestId("approval-reject")).toHaveCount(0);
});
