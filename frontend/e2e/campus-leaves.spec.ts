// M5-LEAVE-04 C 端请假页面（接口 mock）：入口权限、列表分页、新建/校验/幂等提交、
// 草稿编辑/删除、待审批撤回权限、驳回理由与阻塞态展示。

import { expect, test } from "@playwright/test";

import { mockAuth } from "./helpers/auth-mock";
import { mockLeaveApi } from "./helpers/leave-mock";

const REASON = "身体不适需要回家休息并就医复查，特此向老师请假，希望老师批准。".repeat(2);

function studentAuth(permissions: string[]) {
  return {
    user: { realm: "tenant" as const, roles: ["student"], permissions },
  };
}

test.describe("请假入口权限渲染", () => {
  test("持 campus.leave.create → 首页显示「我的请假」", async ({ page }) => {
    mockAuth(page, studentAuth(["campus.leave.create"]));
    await page.goto("/");
    await expect(page.getByTestId("go-leaves")).toBeVisible();
  });

  test("无 campus.leave.create → 首页不渲染请假入口", async ({ page }) => {
    mockAuth(page, studentAuth(["campus.chat.use"]));
    await page.goto("/");
    await expect(page.getByTestId("go-leaves")).toHaveCount(0);
  });
});

test.describe("请假列表", () => {
  test("状态/摘要展示 + 游标分页加载更多 + 进入详情", async ({ page }) => {
    mockAuth(page, studentAuth(["campus.leave.create"]));
    const handles = await mockLeaveApi(page, {
      pageSize: 1,
      leaves: [
        { id: "leave-a", status: "DRAFT", start_date: "2026-12-18", end_date: "2026-12-19" },
        {
          id: "leave-b",
          status: "REJECTED",
          start_date: "2026-12-10",
          end_date: "2026-12-11",
          decision_reason: "材料不完整，请补充就诊证明",
        },
      ],
    });
    await page.goto("/leaves");
    await expect(page.getByTestId("leave-item-leave-b")).toHaveCount(0);
    await expect(page.getByTestId("leave-item-leave-a")).toBeVisible();
    await expect(page.getByTestId("leave-status-leave-a")).toHaveText("草稿");
    await expect(page.getByTestId("leave-load-more")).toBeVisible();
    await page.getByTestId("leave-load-more").click();
    await expect(page.getByTestId("leave-item-leave-b")).toBeVisible();
    await expect(page.getByTestId("leave-status-leave-b")).toHaveText("已驳回");
    await expect(page.getByTestId("leave-load-more")).toHaveCount(0);
    const listPaths = handles.requests
      .filter((item) => item.method === "GET" && item.path.startsWith("/api/v1/campus/leaves"))
      .map((item) => item.path);
    expect(listPaths).toContain("/api/v1/campus/leaves?limit=20&cursor=cursor-1");
    await page.getByTestId("leave-item-leave-b").click();
    await expect(page).toHaveURL(/\/leaves\/leave-b$/);
    await expect(page.getByTestId("leave-detail-status")).toHaveText("已驳回");
  });

  test("阻塞码展示并禁用新建", async ({ page }) => {
    mockAuth(page, studentAuth(["campus.leave.create"]));
    await mockLeaveApi(page, {
      leaves: [],
      blockers: ["LEAVE_CLASS_NOT_ASSIGNED", "LEAVE_APPROVER_UNAVAILABLE"],
    });
    await page.goto("/leaves");
    await expect(page.getByTestId("leave-blockers")).toContainText("尚未分配班级");
    await expect(page.getByTestId("leave-blockers")).toContainText("暂无可选审批人");
    await expect(page.getByTestId("leave-new")).toBeDisabled();
    await expect(page.getByTestId("leave-empty")).toBeVisible();
  });
});

test.describe("新建/编辑请假", () => {
  test("新建 → 保存并提交：资料快照、角色兜底、自动天数、幂等键与载荷 → 详情撤回", async ({
    page,
  }) => {
    mockAuth(page, studentAuth(["campus.leave.create", "campus.leave.withdraw"]));
    const handles = await mockLeaveApi(page, { leaves: [] });
    await page.goto("/");
    await page.getByTestId("go-leaves").click();
    await expect(page).toHaveURL(/\/leaves$/);
    await page.getByTestId("leave-new").click();
    await expect(page).toHaveURL(/\/leaves\/new$/);

    await expect(page.getByTestId("leave-profile-name")).toContainText("张三");
    await expect(page.getByTestId("leave-profile-no")).toContainText("S2026001");
    await expect(page.getByTestId("leave-profile-class")).toContainText("高一(1)班");
    await expect(page.getByTestId("leave-approver-teacher-1")).toContainText("李老师");
    await expect(page.getByTestId("leave-approver-teacher-2")).toContainText("辅导员");

    await page.getByTestId("leave-start-date").locator("input").fill("2026-12-18");
    await page.getByTestId("leave-end-date").locator("input").fill("2026-12-19");
    await expect(page.getByTestId("leave-days")).toContainText("2 天");
    await page.getByTestId("leave-reason").locator("textarea").fill(`  ${REASON}  `);
    await page.getByTestId("leave-approver-teacher-1").click();

    await page.getByTestId("leave-save-submit").click();
    await expect(page).toHaveURL(/\/leaves\/leave-1$/);
    await expect(page.getByTestId("leave-detail-status")).toHaveText("待审批");
    await expect(page.getByTestId("leave-detail-reason")).toContainText("身体不适");
    await expect(page.getByTestId("leave-detail-approver")).toContainText("李老师");

    const create = handles.requests.find(
      (item) => item.method === "POST" && item.path === "/api/v1/campus/leaves",
    );
    expect(create).toBeTruthy();
    expect(create?.idempotencyKey).toMatch(/^[A-Za-z0-9._:-]{8,128}$/);
    expect(create?.body).toEqual({
      approver_id: "teacher-1",
      reason: REASON,
      days: 2,
      start_date: "2026-12-18",
      end_date: "2026-12-19",
    });
    const submit = handles.requests.find(
      (item) => item.method === "POST" && item.path === "/api/v1/campus/leaves/leave-1/submit",
    );
    expect(submit?.idempotencyKey).toMatch(/^leave-submit-/);
    expect(submit?.idempotencyKey).not.toBe(create?.idempotencyKey);

    // 同一链路继续撤回
    await page.getByTestId("leave-withdraw").click();
    await page.getByRole("button", { name: "确认" }).click();
    await expect(page.getByTestId("leave-detail-status")).toHaveText("已撤回");
    await expect(page.getByTestId("leave-detail-decided")).toContainText("撤回时间");
    expect(
      handles.requests.some(
        (item) => item.method === "POST" && item.path === "/api/v1/campus/leaves/leave-1/withdraw",
      ),
    ).toBe(true);
  });

  test("非草稿进入编辑页：显示只读提示且输入控件禁用", async ({ page }) => {
    mockAuth(page, studentAuth(["campus.leave.create"]));
    await mockLeaveApi(page, { leaves: [{ id: "leave-p", status: "PENDING" }] });
    await page.goto("/leaves/leave-p/edit");
    await expect(page.getByTestId("leave-form-readonly")).toBeVisible();
    await expect(page.getByTestId("leave-reason").locator("textarea")).toBeDisabled();
    await expect(page.getByTestId("leave-start-date").locator("input")).toBeDisabled();
    await expect(page.getByTestId("leave-save-draft")).toBeDisabled();
    await expect(page.getByTestId("leave-save-submit")).toBeDisabled();
  });

  test("提交成功但响应丢失：重试跳过 PATCH，复用同一提交幂等键重放成功", async ({ page }) => {
    mockAuth(page, studentAuth(["campus.leave.create"]));
    const handles = await mockLeaveApi(page, { leaves: [], dropFirstSubmitResponse: true });
    await page.goto("/leaves/new");
    await page.getByTestId("leave-start-date").locator("input").fill("2026-12-18");
    await page.getByTestId("leave-end-date").locator("input").fill("2026-12-19");
    await page.getByTestId("leave-reason").locator("textarea").fill(REASON);
    await page.getByTestId("leave-approver-teacher-1").click();

    await page.getByTestId("leave-save-submit").click();
    await expect(page.getByTestId("leave-form-error")).toBeVisible();
    await expect(page).toHaveURL(/\/leaves\/new$/);

    await page.getByTestId("leave-save-submit").click();
    await expect(page).toHaveURL(/\/leaves\/leave-1$/);
    await expect(page.getByTestId("leave-detail-status")).toHaveText("待审批");

    const creates = handles.requests.filter(
      (item) => item.method === "POST" && item.path === "/api/v1/campus/leaves",
    );
    const patches = handles.requests.filter((item) => item.method === "PATCH");
    const submits = handles.requests.filter(
      (item) => item.method === "POST" && item.path === "/api/v1/campus/leaves/leave-1/submit",
    );
    expect(creates).toHaveLength(1);
    expect(patches).toHaveLength(0);
    expect(submits).toHaveLength(2);
    expect(submits[0].idempotencyKey).toMatch(/^leave-submit-/);
    expect(submits[1].idempotencyKey).toBe(submits[0].idempotencyKey);
    expect(handles.leaves[0]?.status).toBe("PENDING");
  });

  test("提交业务错误 422：展示后端信封 message，重试不重复建草稿", async ({ page }) => {
    mockAuth(page, studentAuth(["campus.leave.create"]));
    const handles = await mockLeaveApi(page, {
      leaves: [],
      submitError: {
        status: 422,
        code: "LEAVE_APPROVER_INVALID",
        message: "审批人必须是本班班主任或辅导员",
      },
    });
    await page.goto("/leaves/new");
    await page.getByTestId("leave-start-date").locator("input").fill("2026-12-18");
    await page.getByTestId("leave-end-date").locator("input").fill("2026-12-19");
    await page.getByTestId("leave-reason").locator("textarea").fill(REASON);
    await page.getByTestId("leave-approver-teacher-1").click();

    await page.getByTestId("leave-save-submit").click();
    await expect(page.getByTestId("leave-form-error")).toHaveText("审批人必须是本班班主任或辅导员");
    await expect(page).toHaveURL(/\/leaves\/new$/);
    await page.getByTestId("leave-save-submit").click();
    await expect(page.getByTestId("leave-form-error")).toHaveText("审批人必须是本班班主任或辅导员");
    const creates = handles.requests.filter(
      (item) => item.method === "POST" && item.path === "/api/v1/campus/leaves",
    );
    const patches = handles.requests.filter((item) => item.method === "PATCH");
    expect(creates).toHaveLength(1);
    expect(patches).toHaveLength(0);
  });

  test("前端校验与后端同口径：不足 50 字/日期倒置/未选审批人均不发请求", async ({ page }) => {
    mockAuth(page, studentAuth(["campus.leave.create"]));
    const handles = await mockLeaveApi(page, { leaves: [] });
    await page.goto("/leaves/new");
    await expect(page.getByTestId("leave-form-blockers")).toHaveCount(0);

    await page.getByTestId("leave-save-draft").click();
    await expect(page.getByTestId("leave-form-error")).toContainText("请假缘由不少于 50 字");
    expect(handles.requests.filter((item) => item.method === "POST")).toHaveLength(0);

    await page.getByTestId("leave-start-date").locator("input").fill("2026-12-20");
    await page.getByTestId("leave-end-date").locator("input").fill("2026-12-18");
    await page.getByTestId("leave-reason").locator("textarea").fill(REASON);
    await page.getByTestId("leave-save-draft").click();
    await expect(page.getByTestId("leave-form-error")).toContainText("结束日期不能早于开始日期");
    await expect(page.getByTestId("leave-days")).toContainText("—");

    await page.getByTestId("leave-end-date").locator("input").fill("2026-12-20");
    await expect(page.getByTestId("leave-days")).toContainText("1 天");
    await page.getByTestId("leave-save-draft").click();
    await expect(page.getByTestId("leave-form-error")).toContainText(
      "请选择班主任或辅导员作为审批人",
    );
    expect(handles.requests.filter((item) => item.method === "POST")).toHaveLength(0);
  });

  test("表单阻塞态：提示原因并禁用保存/提交", async ({ page }) => {
    mockAuth(page, studentAuth(["campus.leave.create"]));
    await mockLeaveApi(page, {
      leaves: [],
      blockers: ["LEAVE_STUDENT_PROFILE_INCOMPLETE"],
    });
    await page.goto("/leaves/new");
    await expect(page.getByTestId("leave-form-blockers")).toContainText("学生档案缺少姓名或学号");
    await expect(page.getByTestId("leave-save-draft")).toBeDisabled();
    await expect(page.getByTestId("leave-save-submit")).toBeDisabled();
  });

  test("编辑草稿 → 保存（PATCH）→ 删除草稿（确认后 DELETE）", async ({ page }) => {
    mockAuth(page, studentAuth(["campus.leave.create"]));
    const handles = await mockLeaveApi(page, {
      leaves: [{ id: "leave-1", status: "DRAFT" }],
    });
    await page.goto("/leaves/leave-1/edit");
    await expect(page.getByTestId("leave-reason").locator("textarea")).toHaveValue(
      "身体不适需要回家休息并就医复查，特此向老师请假，望批准。".repeat(2),
    );
    await expect(page.getByTestId("leave-approver-teacher-1")).toBeVisible();
    await page.getByTestId("leave-reason").locator("textarea").fill(`${REASON}补充说明。`);
    await page.getByTestId("leave-save-draft").click();
    await expect(page).toHaveURL(/\/leaves\/leave-1$/);
    await expect(page.getByTestId("leave-detail-reason")).toContainText("补充说明");
    const patch = handles.requests.find((item) => item.method === "PATCH");
    expect(patch?.path).toBe("/api/v1/campus/leaves/leave-1");
    expect(patch?.body).toMatchObject({ reason: `${REASON}补充说明。`, days: 2 });
    expect(patch?.idempotencyKey).toBeNull();

    await page.getByTestId("leave-delete").click();
    await page.getByRole("button", { name: "确认" }).click();
    await expect(page).toHaveURL(/\/leaves$/);
    expect(handles.requests.some((item) => item.method === "DELETE")).toBe(true);
    await expect(page.getByTestId("leave-empty")).toBeVisible();
  });
});

test.describe("请假详情操作与结果展示", () => {
  test("待审批 + 有撤回权限 → 确认后撤回成功；无撤回权限不显示按钮", async ({ page }) => {
    mockAuth(page, studentAuth(["campus.leave.create", "campus.leave.withdraw"]));
    const handles = await mockLeaveApi(page, {
      leaves: [{ id: "leave-p", status: "PENDING", submitted_at: "2026-12-18T09:00:00+08:00" }],
    });
    await page.goto("/leaves/leave-p");
    await expect(page.getByTestId("leave-detail-status")).toHaveText("待审批");
    await page.getByTestId("leave-withdraw").click();
    await page.getByRole("button", { name: "确认" }).click();
    await expect(page.getByTestId("leave-detail-status")).toHaveText("已撤回");
    await expect(page.getByTestId("leave-withdraw")).toHaveCount(0);
    const withdraw = handles.requests.find((item) => item.path.endsWith("/leave-p/withdraw"));
    expect(withdraw?.method).toBe("POST");

    await page.unroute("**/api/v1/campus/leaves**");
    mockAuth(page, studentAuth(["campus.leave.create"]));
    await mockLeaveApi(page, { leaves: [{ id: "leave-p2", status: "PENDING" }] });
    await page.goto("/leaves/leave-p2");
    await expect(page.getByTestId("leave-detail-status")).toHaveText("待审批");
    await expect(page.getByTestId("leave-withdraw")).toHaveCount(0);
  });

  test("已驳回：展示驳回理由与审批人尾号，无操作按钮", async ({ page }) => {
    mockAuth(page, studentAuth(["campus.leave.create", "campus.leave.withdraw"]));
    await mockLeaveApi(page, {
      leaves: [
        {
          id: "leave-r",
          status: "REJECTED",
          approver_id: "unknown-teacher-9999",
          decision_reason: "材料不完整，请补充就诊证明",
          decided_at: "2026-12-18T10:00:00+08:00",
        },
      ],
    });
    await page.goto("/leaves/leave-r");
    await expect(page.getByTestId("leave-detail-status")).toHaveText("已驳回");
    await expect(page.getByTestId("leave-detail-decision-reason")).toHaveText(
      "材料不完整，请补充就诊证明",
    );
    await expect(page.getByTestId("leave-detail-approver")).toContainText("审批人尾号 9999");
    await expect(page.getByTestId("leave-edit")).toHaveCount(0);
    await expect(page.getByTestId("leave-submit")).toHaveCount(0);
    await expect(page.getByTestId("leave-delete")).toHaveCount(0);
    await expect(page.getByTestId("leave-withdraw")).toHaveCount(0);
  });

  test("草稿详情可提交申请（确认后 POST submit 带幂等键）", async ({ page }) => {
    mockAuth(page, studentAuth(["campus.leave.create"]));
    const handles = await mockLeaveApi(page, { leaves: [{ id: "leave-d", status: "DRAFT" }] });
    await page.goto("/leaves/leave-d");
    await expect(page.getByTestId("leave-edit")).toBeVisible();
    await page.getByTestId("leave-submit").click();
    await page.getByRole("button", { name: "确认" }).click();
    await expect(page.getByTestId("leave-detail-status")).toHaveText("待审批");
    const submit = handles.requests.find(
      (item) => item.method === "POST" && item.path === "/api/v1/campus/leaves/leave-d/submit",
    );
    expect(submit?.idempotencyKey).toMatch(/^leave-submit-/);
  });
});
