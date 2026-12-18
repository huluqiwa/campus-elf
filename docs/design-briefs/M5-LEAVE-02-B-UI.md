# M5-LEAVE-02-B-UI — B 端审批中心请假审批前端适配 实现前设计简报

- 状态：已确认并实施（2026-12-18）
- 归属：M5 LEAVE-02 / APV-03 管理端页面
- 前置：M5-LEAVE-01-02 后端已合并（PR #208，迁移 head `b9c2d4e6f8a1`）

## 1. 目标与验收

在现有 B 端审批中心（`frontend/apps/admin/src/views/ApprovalsView.vue`）里支持查看与处理 `LEAVE` 类型审批单，复用现有待办/已办、分页、详情抽屉与错误处理，不改后端契约。

| 编号 | 验收 |
|---|---|
| M5-LEAVE-B-UI-1 | 审批列表对 `LEAVE` 显示类型「请假申请」；行标题、状态、提交时间沿用后端返回 |
| M5-LEAVE-B-UI-2 | 详情抽屉对 `LEAVE` 显示「请假信息」：学生姓名、学号、班级、起止日期、天数、请假缘由、审批人（尾号）；不显示 KB 版本快照 |
| M5-LEAVE-B-UI-3 | 通过/驳回按钮按类型校验权限：`KB_DOCUMENT` 要 `school.kb.approval`，`LEAVE` 要 `school.approval.leave`；只持任一审批权限时另一类型给缺权限提示，不展示必然失败按钮；后端仍是唯一门禁 |
| M5-LEAVE-B-UI-4 | `LEAVE` 单不出现「撤销我的提交」按钮并提示由学生在 C 端撤回（审批中心 cancel 对 LEAVE 固定 409，不展示必然失败入口） |
| M5-LEAVE-B-UI-5 | 通过确认文案对 `LEAVE` 写明「通过后该请假申请生效」而非 KB 的「可创建构建任务」；驳回理由必填/≤500 字沿用现有前端预检与 409/403 处理 |
| M5-LEAVE-B-UI-6 | KB 审批中心原有单测与 mock E2E 全绿；不改变 KB 审批流程与任何后端接口 |

## 2. 候选方案

| 方案 | 做法 | 优点 | 缺点/成本 | 风险 | 对 spec/design 影响 |
|---|---|---|---|---|---|
| A（选） | 在现有审批中心按 `type_code` 分支：统一列表，详情抽屉按类型渲染快照与动作门禁 | 复用既有游标分页、403/409、审计入口和路由/菜单；新增类型改动集中；符合「统一审批中心」 | 抽屉/纯逻辑出现按类型分支，未来第三种类型需继续扩展 | 前端门禁只做体验预检，后端权限与状态机仍是权威；误放行最坏被后端 403/409 | 无；契约不变 |
| B | 新增独立「请假审批」页面与菜单 | 页面内可专门优化请假表单展示 | 重复实现分页/失败横幅/详情/动作，菜单权限与路由清单增加；偏离统一审批中心 | 两套审批页面分叉，易出现口径漂移 | 需改菜单/路由/RBAC 清单，成本高 |

## 3. 选择结论

选 A：当前页面已经承接 KB 审批的全部通用能力，后端也已按 `type_code` 动态分发与返回 `payload` 快照；在现有页面补 `LEAVE` 类型分支是成本最低、最符合统一审批中心定位的做法，不改后端与数据模型。

## 4. 实现顺序（TDD 红→绿→重构）

1. `approval-logic.ts`：类型文案、类型→审批权限映射、`decideGate`（类型→权限→状态）、`cancelGate`（仅 KB 可撤销）、请假快照提取与类型化确认/成功文案。
2. `approval-logic.test.ts`：补 LEAVE 相关单测并调整旧「LEAVE 不支持」断言为未知类型。
3. `ApprovalDetailDrawer.vue`：独立渲染请假信息区块，确认/成功文案按类型切换，隐藏 LEAVE 撤销入口。
4. `approval-mock.ts` + `admin-approvals.spec.ts`：加请假单夹具与 mock E2E（仅持 `school.approval.leave` 可审批请假、缺权限提示、无撤销、详情字段、通过刷新）。
5. 跑受影响前端单测、类型检查与 mock E2E；再按项目流程独立审查、PR、CI。

## 5. 测试策略

- 单测：`frontend/apps/admin/src/approval-logic.test.ts`（类型文案、类型权限门禁、取消门禁、快照提取、确认文案）。
- Mock E2E：`frontend/e2e/admin-approvals.spec.ts`（混合 KB/请假列表、请假详情、通过、权限差异、无撤销按钮）。
- 回归：既有 `approval-logic.test.ts` 与 `admin-approvals.spec.ts` 全部用例。
- 后端不涉及；不新增 API 或迁移。

## 6. 预判技术债

无新增；沿用既有前端口径（审批人显示尾号、后端唯一门禁、mock 与后端契约同步的既有 TD 口径）。

## 7. 高风险确认

不改变认证、租户隔离、后端权限或状态机，仅做页面展示与体验层预检；后端仍对所有动作鉴权。用户已明确要求自主推进下一步，本点直接实施并在 CI 通过后合并。

## 8. 实施记录（2026-12-18）

- 代码：`frontend/apps/admin/src/approval-logic.ts`（LEAVE 类型文案、类型→权限映射、决策/撤销门禁、请假快照与类型化文案）、`approval-logic.test.ts`、`components/ApprovalDetailDrawer.vue`（请假信息区块与类型化确认/提示）、`e2e/helpers/approval-mock.ts`（请假快照夹具、LEAVE cancel 409）、`e2e/admin-approvals.spec.ts`（2 条请假审批用例）。
- 本地验证：`pnpm --filter admin test:unit` 208 passed（含 `approval-logic.test.ts` 18）；`pnpm typecheck` 全包通过；变更文件 eslint + prettier 通过；`pnpm build` + `playwright test e2e/admin-approvals.spec.ts --project=admin` **15 passed**（原 13 + 新 2）。
- 独立审查：**0 Blocker / 0 Major / 7 Minor，通过**（Minor 非阻塞）。
- 待提交 PR 与 CI 验证。