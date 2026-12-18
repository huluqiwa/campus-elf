# M5-LEAVE-04 C 端请假页面 实现前设计简报

- 状态：已确认并实施（2026-12-18，用户已要求自主推进，按既定流程实施）
- 归属：M5 LEAVE-01/02 C 端 H5 页面（学生）
- 前置：后端请假 7 端点 + `GET /campus/leaves/form-context` 已合并（PR #208 → `4333a1a`、PR #210 → `197a11d`）；管理端审批中心已支持 LEAVE 审批（PR #209 → `44b319d`）

## 1. 目标与验收

让学生在 C 端 H5 完成请假全流程：查看本人请假列表、填写/编辑草稿、选择本班班主任或辅导员、提交、查看审批结果/驳回理由、撤回待审批申请、删除草稿。复用既有 Vant 4 组件与 `AuthSession.request` 基建，不改后端契约、无迁移。

| 编号 | 验收 |
|---|---|
| M5-LEAVE-CUI-1 | 首页在持 `campus.leave.create` 权限时展示「我的请假」入口；无权限不展示 |
| M5-LEAVE-CUI-2 | `/leaves` 列表展示状态标签、起止日期/天数、请假缘由摘要；游标分页「加载更多」/到底提示；空列表提示；可从列表进入新建/详情 |
| M5-LEAVE-CUI-3 | `/leaves/new` 与 `/leaves/:id/edit` 表单：展示 `form-context` 的姓名/学号/班级（只读）；审批人单选来自 `approvers`，`display_name` 为空按 `roles` 显示「班主任」「辅导员」或两者；开始/结束日期选择后自动计算含首尾天数；缘由 50–1000 字计数 |
| M5-LEAVE-CUI-4 | 表单主操作：保存草稿（新建用 `Idempotency-Key` 创建草稿；编辑 PATCH）；保存并提交（草稿保存后以独立 `Idempotency-Key` 调 submit）；同一动作重试复用同一幂等键，防止重复建单/重复提交 |
| M5-LEAVE-CUI-5 | 提交前前端校验与后端同口径：缘由 trim 后 50–1000 字、开始/结束日期必填且结束≥开始、含首尾天数 1..366、必须选审批人；校验失败就地提示不发请求；`blockers` 存在时显示原因并禁用新建/提交 |
| M5-LEAVE-CUI-6 | `/leaves/:id` 详情：状态、学生/学号/班级快照、起止日期/天数、缘由、审批人（能从上下文匹配显示姓名，否则「审批人尾号 xxxx」）、驳回理由/审批时间；DRAFT 可编辑/提交/删除草稿（确认后 DELETE 204）；PENDING 可撤回（确认后 POST withdraw，仅 `campus.leave.withdraw` 权限）；APPROVED/REJECTED/WITHDRAWN 只读 |
| M5-LEAVE-CUI-7 | 错误使用后端信封 `detail.message`（数组 detail 归一）通过 toast/dialog 展示；操作中按钮 loading 防重复点击 |
| M5-LEAVE-CUI-8 | api-client 新增 `createLeaveApi`（snake_case ↔ camelCase 映射，所有请求走 `session.request`，`Idempotency-Key` 头），补单测覆盖 7 个端点映射与错误传播 |
| M5-LEAVE-CUI-9 | 新增 Playwright mock E2E：首页入口/无权限隐藏、列表→新建→保存提交→详情→撤回完整链路、草稿校验与删除、驳回理由展示、权限/阻塞态。既有 C 端 E2E 回归通过；`pnpm typecheck`、`pnpm build`、变更文件 eslint/prettier 通过 |

不包含：通知/outbox、附件上传、B 端审批（已由 PR #209 完成）、后端改动。

## 2. 候选方案

| 方案 | 做法 | 优点 | 缺点/成本 | 风险 | 对 spec/design 影响 |
|---|---|---|---|---|---|
| A（选） | 在 `apps/campus` 新增 `/leaves`、`/leaves/new`、`/leaves/:id`、`/leaves/:id/edit` 四个 Vant 页面；`packages/api-client` 新增 `leave.ts` 强类型封装；首页加入口按钮 | 与现有 C 端聊天/会话页面同构；API 映射可单测；mock E2E 可覆盖 UI 门禁；不改后端契约 | 新增 3 个视图 + 1 个 api-client 文件与测试；页面较多但均薄 | 表单幂等键与校验口径需与后端一致；已在逻辑中集中并对齐提示 | `docs/design.md` 前端页面清单补 C 端请假；`docs/test-plan.md` BS-27 补 C 端 UI 证据 |
| B | 在 `apps/admin` 复用桌面组件给 C 端用 | 少写页面 | 与学生移动端场景不符（AGENTS 明确 C 端 Vant 4），权限/路由/会话基建不同 | 体验与架构倒退 | 不选 |
| C | 只做表单页不做列表/详情 | 工作量小 | 学生无法查看状态/驳回理由/撤回，验收 M5-LEAVE-01/02 的 C 端闭环缺失 | 功能不完整 | 不选 |

## 3. 选择结论

选 A。四个路由职责单一（列表、表单、详情；编辑复用表单组件条件分支），API 封装集中在 `packages/api-client/src/leave.ts` 并由 vitest 锁定映射；表单把「保存草稿 / 保存并提交」都落在同一套前端校验与幂等键管理上，避免重复建单。不选 B/C 的理由见上。

### 关键假设与口径

- 权限：页面路由不做硬门禁（与现有 chat 路由一致，后端 403 为准）；首页入口按 `campus.leave.create` 展示；详情撤回按钮按 `campus.leave.withdraw` 与状态 `PENDING` 展示。
- 天数：表单只用日期选择自动算 `days = 结束 − 开始 + 1`，不提供手改；无日期或区间非法时不提交并提示。
- 审批人：来自 `GET /campus/leaves/form-context`，空 `display_name` 用 `roles` 兜底（`HEAD_TEACHER`→班主任，`COUNSELOR`→辅导员，两者→班主任/辅导员）；不显示登录名/邮箱。
- 幂等键：`leave-<crypto.randomUUID()>` 符合后端 `^[A-Za-z0-9._:-]{8,128}$`；编辑器打开新建页为创建草稿生成一次，保存草稿重试复用；「保存并提交」为 submit 单独生成并在重试复用；新建时若创建草稿已成功，后续重试只走更新草稿不重复创建（本地记录已建 `id`）。
- 撤回：仅 `PENDING`；使用 `POST /campus/leaves/{id}/withdraw` 无请求体无幂等键（后端端点契约）；成功后刷新详情显示 WITHDRAWN。
- 删除草稿：仅 `DRAFT`，`showDialog` 二次确认后 `DELETE`，成功后返回列表。
- 状态文案：`DRAFT=草稿`、`PENDING=待审批`、`APPROVED=已通过`、`REJECTED=已驳回`、`WITHDRAWN=已撤回`。

## 4. 实现顺序（TDD 红→绿→重构）

1. `packages/api-client/src/leave.ts` + `leave.test.ts`（先写失败单测：路径/方法/头/body/响应映射/204 删除/错误传播），`index.ts` 导出；`pnpm --filter @campus-elf/api-client test`。
2. `apps/campus/src/leave-logic.ts`（纯函数：状态/角色文案、日期天数计算、表单校验、错误信息归一、`requestErrorText`）与视图复用。
3. `apps/campus/src/views/`：`LeavesView.vue`、`LeaveFormView.vue`、`LeaveDetailView.vue`；`router/index.ts` 注册路由；`HomeView.vue` 加权限入口。
4. `e2e/helpers/leave-mock.ts` 有状态 mock（form-context、列表分页、创建/更新/提交/撤回/删除、404/409/422）与 `e2e/campus-leaves.spec.ts`。
5. 验证：api-client 单测、全 workspace `pnpm typecheck`、变更文件 eslint/prettier、`pnpm build`、`pnpm exec playwright test e2e/campus-leaves.spec.ts e2e/campus.spec.ts --project=campus`；独立审查；PR + CI。
6. 文档回写：`docs/design.md` 前端页面清单、`docs/handoff.md` §1、`README.md`、`docs/test-plan.md` BS-27、`docs/review-log.md`、`docs/tech-debt.md`。

## 5. 测试策略

- 单元（vitest，api-client）：`leave.test.ts` 覆盖 `getFormContext/list/get/create/update/delete/submit/withdraw` 请求路径/方法/查询/JSON/幂等头/响应映射；删除 204 无 body；`ApiError` 传播。
- Mock E2E（Playwright，chromium）：`campus-leaves.spec.ts` 全 mock `/api/v1/campus/leaves*`；断言 UI 字段、校验拦截（未发 POST）、创建→提交请求体与 `Idempotency-Key` 头、列表分页、详情操作按钮按状态/权限、驳回理由显示、删除确认、撤回、阻塞态；`campus.spec.ts` 首页回归。
- 真后端链路（不新增本地全栈 E2E）：后端 API 已在 PR #208/#210 的集成与业务场景覆盖；本点不改后端。
- 静态：`pnpm typecheck`、`pnpm build`、变更文件 eslint + prettier、`git diff --check`。

## 6. 预判技术债

| 编号 | 内容 | 处置 |
|---|---|---|
| TD-553（实施时登记） | C 端页面未接真实后端全栈 E2E，仅有 mock E2E 与后端集成/业务场景分别覆盖 | 已延后（后续 E2E 全栈覆盖扩展时复用）；不阻塞本点 |
| TD-554（实施时登记） | 审批人姓名只从 `form-context` 当前班级选项匹配；若审批后学生转班，详情里旧审批人无法匹配姓名，只能显示 ID 尾号 | 已延后（后端详情补审批人快照/显示名时收口） |

## 7. 高风险确认

本点为 C 端只读展示与表单交互，所有写操作仍由后端鉴权/租户/幂等/状态机兜底；前端校验仅改善体验，不作为安全边界。用户已明确要求自主推进下一功能点，本点直接实施并在 CI 通过后合并。

## 8. 实施记录（2026-12-18）

- 代码：`frontend/packages/api-client/src/leave.ts` + `leave.test.ts` + `index.ts` 导出；`frontend/apps/campus/src/leave-logic.ts`、`leave-api.ts`、`views/LeavesView.vue`、`views/LeaveFormView.vue`、`views/LeaveDetailView.vue`、`views/HomeView.vue`、`router/index.ts`；`frontend/e2e/helpers/leave-mock.ts`、`frontend/e2e/campus-leaves.spec.ts`。
- 测试：api-client `leave.test.ts` 10 条通过（全量 11 文件 134）；修复后 campus 全量 mock E2E **39 passed**（`campus-leaves.spec.ts` 14 例 + 既有 25 例回归）；`pnpm typecheck`、`pnpm build`、变更文件 eslint/prettier 通过。
- 文档：`docs/design.md` §5.10 补 C 端请假页面说明（已移到 API 表格之后避免截断表格）；`docs/handoff.md` §1、`README.md`、`docs/test-plan.md` BS-27 回写并更正为 14+25=39；`docs/tech-debt.md` 登记 TD-553/TD-554 并补复查时点（不晚于 2026-12-31）。
- 独立审查：首轮 **0 Blocker / 1 Major / 7 Minor，不通过**（PR #211 合并后结论才回传，此前 review-log 误记为通过已更正）。M1：提交已在服务端成功但响应丢失时，重试先 PATCH 命中 `LEAVE_NOT_DRAFT` 409，永远不会用保留的 submitKey 重放；修复：记录最近一次成功保存的表单快照，字段未变且已有 submitKey 时跳过 PATCH 直接用原幂等键重放 `submit`，字段变动同时重置 createKey/submitKey，遇 `LEAVE_NOT_DRAFT` 跳详情恢复；补“响应丢失→重试同键成功、0 PATCH”、422 信封展示且不重复建草稿、非草稿编辑只读禁用、撤回时间标签等用例。Minor 1/2/3/5/6/7 一并修复（控件禁用、撤回时间标签、Unicode 码点计数、design.md 表格、测试计数与合并状态、TD 复查时点）；Minor 4 已由新增用例覆盖（`leave-logic` 独立单测留待 api-client/campus 测试体系扩展）。
- 复审：**0 Blocker / 0 Major / 2 Minor 通过**（2 Minor 转 TD-555/TD-556：`leave-logic` 纯函数独立单测留待引入测试运行器；创建响应丢失后改字段重试可能遗留旧草稿）。
- 已合并 PR #212 → `0e8fb86`；PR CI e2e 3m11s / frontend 41s / secrets-and-deps 39s 全绿。