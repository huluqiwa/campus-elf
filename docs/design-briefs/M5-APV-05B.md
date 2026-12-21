# M5-APV-05B 审批中心前端（抄送/筛选/超时展示/超时配置）设计简报

> 对应：`docs/spec.md` §3.4 APV-05；`docs/design.md` §4.5；`docs/milestone.md` §8 M5；
> `docs/tech-debt.md` TD-577（APV-05B）、TD-286（附件/多步/自批例外余项）。
> 前序：M5-APV-05 后端 A 部分已合并（PR #224 → `fe0c7e5`，迁移 `d5f1a3c7e9b2`）。
> 本点只做 **APV-05 的前端接入与本点所需的少量后端读接口/读字段补齐**，不做新迁移、不做消息中心页面。

| 项 | 内容 |
|---|---|
| 日期 | 2026-12-21 |
| 状态 | 已实现并验证（2026-12-21，分支 `feature/20261221-apv-05b-approval-frontend`；待独立审查与 PR） |
| 关联功能点 | M5-APV-05B：管理端审批中心三页签/筛选、抄送人展示与设置、超时状态展示、超时阈值配置页 |
| 验收引用 | `docs/spec.md` §3.4 APV-05、`docs/design.md` §4.5、`docs/milestone.md` §8 M5、TD-577 |

## 1. 目标与验收

### 1.1 目标

1. **审批中心三页签与筛选**：`/approvals` 从「待办/已办」扩展为「待办/已办/抄送」三页签；待办支持按审批类型筛选，已办/抄送支持按审批类型 + 终态筛选（已通过/已驳回/已撤销，与后端 `DONE_STATUS_FILTERS` 一致）。筛选变更回到第 1 页；各页签保留自己的页码与筛选；保留既有游标翻页、失败保留旧行 + 「数据可能不是最新」横幅。
2. **抄送人展示与设置**：
   - 详情抽屉展示抄送人姓名（不是 UUID），无抄送显示「暂无抄送人」；
   - PENDING 且当前用户有权设置抄送时显示「编辑抄送」入口；编辑弹窗可搜索并多选符合后端资格的本校账号，最多 20 人，保存走 `PUT /school/approvals/{id}/cc` 整体替换；终态只读展示；
   - 权限门禁以**后端返回的 `can_edit_cc`** 为准（后端把现有 `replace_cc_recipients` 的判定抽成共用函数，详情与本点新增的候选清单接口复用，避免前端手抄 LEAVE「本单指定审批人」规则）；后端仍为最终门禁，403/409/422 按服务端 message 提示并刷新详情。
3. **超时催办/升级状态展示**：详情抽屉步骤区显示 `reminded_at`（已催办时间）与 `escalated_at`（已升级时间）标签；未触发不展示。
4. **超时阈值配置页**：新增路由 `/settings/approval-types`（权限 `school.approval.config`）和侧边菜单「审批超时配置」；列出三类审批的当前提醒/升级小时数，支持弹窗修改（整数 1–720，升级必须大于提醒，理由 1–200 字必填），保存调 `PUT /school/approval-types/{code}`，保存后刷新行；非法输入前端提示，后端 403/422 显示服务端 message。
5. **`api-client` 同步**：新增 `listCc`、`replaceCc`、`listCcCandidates`、`listApprovalTypeConfigs`、`updateApprovalTypeConfig`，补全 `ApprovalStepView.reminded_at/escalated_at`、`ApprovalDetailView.cc_recipients/can_edit_cc`，`listTodo/listDone` 增加可选 `type_code`/`status` 查询参数，保持既有调用兼容。

### 1.2 对照验收

- Given 任一持有 `school.approval.todo` 的用户打开 `/approvals`，When 切换待办/已办/抄送页签并选择类型/状态筛选，Then 请求带对应 `type_code`/`status` 参数、筛选变更回第 1 页、空结果显示对应空文案；未选筛选不传空参数。
- Given 提交人或该类型审批人打开 PENDING 审批单详情，When 点击「编辑抄送」搜索并选择本校符合条件账号保存，Then 弹窗只列出后端返回的候选（排除提交人、停用账号、无审批中心权限者；终止单还要求持终止审批权限），保存后详情展示抄送人姓名且新增抄送人收到既有 `APPROVAL_CC_ADDED` 系统站内信；非上述人员或普通抄送人看不到编辑入口，直接调接口仍 403。
- Given LEAVE 单的指定审批人/同租其他持 `school.approval.leave` 教师/提交人分别打开详情，Then 只有提交人与本单指定审批人有编辑入口（`can_edit_cc` 与后端 PUT 判定一致）；终态单 `can_edit_cc=false`，只读展示抄送人。
- Given 步骤已触发催办或升级，When 打开详情，Then 步骤区显示对应「已催办/已升级 + 时间」；未触发不显示。
- Given 持 `school.approval.config` 的超管打开 `/settings/approval-types`，When 修改某类型阈值并填写理由保存，Then 行数据刷新为新值；提醒/升级越界或升级不大于提醒、理由为空时前端拦截；后端非法请求返回 422 时不改本地展示；无该权限的账号菜单不可见，直连路由进 403 页，直接调接口 403。
- Given 抄送我的 PENDING/终态单，When 在「抄送」页签打开详情，Then 可见详情与抄送列表，但无通过/驳回/撤销权（既有规则不变）。

### 1.3 明确不做（本点边界）

- **不建消息中心页面**：当前 `admin` 与 `campus` 前端都没有消息列表页；本点不改消息域表/API，也不新增消息中心路由。系统消息（`sender_id=NULL`、`template_code=APPROVAL_*`）在消息列表里显示为「系统通知」的文案，留给未来消息中心 UI 功能点统一实现；本点只在测试/文档确认后端消息列表接口能正常返回系统消息，不宣称消息中心前端完成（TD-577 拆分，见 §6）。
- 不做 EXPIRED 自动过期/自动转终态、附件元数据/上传、多步审批、自批例外开关（TD-286 余项）。
- 不改既有审批通过/驳回/撤销权限与状态机；不新增数据库迁移。
- 不做移动端 C 端审批页面；本点只改管理端 `apps/admin` 与 `packages/api-client`。

## 2. 候选方案与选择

### D1 页面结构与筛选状态

- **A（选）**：`ApprovalsView` 扩展为待办/已办/抄送三页签；每页签各自维护 `rows/nextCursor/cursorStack/page/筛选条件/失败页`；筛选控件放在页签下方工具栏（类型下拉：全部/知识库文档/请假/账号删除撤权；状态下拉仅已办/抄送：全部/已通过/已驳回/已撤销）；筛选变更清空该页签游标栈并重取第 1 页；切页签重取该页签当前页。抽纯函数生成查询参数与筛选选项，单测覆盖。
- B：待办/已办/抄送拆成三个独立路由页面。导航和空状态重复，且切换成本高；不选。
- C：在当前页数据上做本地筛选。列表是游标分页，只筛当前 20 条会误导用户；不选。

**结论**：选 A。后端只为待办/已办/抄送各提供一份分页接口，前端按页签隔离状态即可；筛选参数直接透传 `type_code`/`status`，不做本地假筛选。

### D2 抄送人姓名与候选清单（涉及少量后端新增）

- **A（选）**：
  1. `ApprovalCcRecipientResponse` 增加只读字段 `display_name: str | None`（详情、`GET /approvals/{id}/cc` 经 PUT 响应都带）；`ApprovalDetailResponse` 增加 `can_edit_cc: bool`（由后端按当前登录人计算，与 PUT 共用判定函数）。
  2. 新增 `GET /school/approvals/{request_id}/cc-candidates?q=&limit=`（默认 20，最大 50；`q` 可选，按 `display_name` 不区分大小写子串匹配；返回 `{items: [{id, display_name}], has_more: bool}`）。权限与 PUT 设置抄送一致（租户 + `school.approval.todo` + 本单提交人或该类型审批人，LEAVE 仅本单指定审批人；仅 PENDING，终态 409 `APPROVAL_ALREADY_DECIDED`），候选集合 = 同租 active、持 `school.approval.todo`、排除提交人；ACCOUNT_TERMINATION 还要求持 `school.approval.account_termination`。返回字段只含 `id` 与 `display_name`，不下发登录名/学号/工号/邮箱。
  3. 前端编辑弹窗用远程搜索多选（`el-select` multiple filterable remote + `remote-method`），打开时先显示详情里已有抄送人姓名，输入姓名搜索候选，最多选 20 人；保存用当前已选 user_id 数组整体 PUT，成功后用响应回填并关闭弹窗。
- B：复用现有 `GET /school/permission-accounts` 当候选源。它要求 `school.permission_account.manage`（普通提交人/审批人没有），且不按审批中心权限过滤，选了也会 422；不选。
- C：只补姓名展示，手填用户 UUID 设置抄送。管理端不可用；不选。
- D：候选清单塞进详情响应。候选可能上百且随搜索变化，详情变重且分页/搜索别扭；不选。

**结论**：选 A。新增的只是两个只读字段 + 一个只读搜索端点，不改表结构、不改 PUT 写契约；`display_name` 为可空，孤儿/匿名化账号详情回退显示「用户 <短 ID>」，前端不崩。

### D3 抄送编辑入口判定放前端还是后端

- **A（选）**：详情返回 `can_edit_cc`，与 `replace_cc_recipients` 共用同一个服务层判定函数；前端只认这个布尔值控制「编辑抄送」按钮，接口 403 时仍按服务端 message toast 并重读详情。
- B：前端按 `submitter_id/type_code/step.approver_id/permissions` 自己算。LEAVE 指定审批人规则容易与后端漂移（APV-05 审查就修过同类越权），不选。
- C：不加 `can_edit_cc`，对所有 PENDING 单都显示按钮，点了再吃 403。普通抄送人/无关用户看到无效按钮，体验差；不选。

**结论**：选 A。

### D4 超时催办/升级状态展示

- **A（选）**：只在详情抽屉的步骤区显示：`reminded_at` 非空显示「已催办 + 本地时间」，`escalated_at` 非空显示「已升级 + 本地时间」，均为小型 tag；步骤状态旁增加提示「超时仅提醒/升级，不会自动过期」。列表不额外请求详情，不显示超时徽标。
- B：列表也显示超时徽标。列表响应没有步骤时间戳，要么前端 N+1 查详情、要么后端改列表响应增加字段；本点只为展示状态引入 N+1/改列表契约不划算，不选。
- C：不做超时展示。TD-577 明确要求，不选。

**结论**：选 A。

### D5 超时阈值配置入口

- **A（选）**：新增独立路由 `/settings/approval-types`，`meta.permission = "school.approval.config"`；侧边菜单增加「审批超时配置」（同权限才显示）。页面用表格/卡片列出 `GET /school/approval-types` 返回的三类配置（类型名、提醒小时、升级小时、启用状态「启用中」），每行「修改」打开弹窗：`el-input-number` 提醒/升级小时（1–720 整数）、`el-input` 理由（1–200 字必填）。前端校验：整数、范围、升级 > 提醒、理由去空白非空且 ≤200；保存调 `PUT /school/approval-types/{code}`，成功后更新该行；403/422 以服务端 message 为主、错误码兜底提示。
- B：作为审批中心第四个页签。`school.approval.config` 与 `school.approval.todo` 是两个权限码，自定义角色可能只有 config 没 todo，页签会被 `/approvals` 路由的 todo 权限挡住；不选。
- C：表格行内直接改、无弹窗。理由字段和校验无法清晰呈现，误触保存风险高；不选。

**结论**：选 A。新增页面与菜单只是体验层门禁，后端 GET/PUT 的 403 + 拒绝审计仍是最终边界。

### D6 系统消息展示文案

- **A（选）**：本点不做消息中心前端；系统消息展示文案不在这轮硬塞进审批中心。仅在 `docs`/TD 中明确契约：消息接口返回 `sender_id=null` 表示系统通知，`template_code` 为 `APPROVAL_*`；后续消息中心页面统一按「系统通知」展示。本点测试如已有后端消息列表用例则确认可读出，不新增前端死代码。
- B：在审批中心塞一个「我的消息」抽屉，只为看系统通知。现有消息域还有普通消息、已读、发件箱等能力，半套 UI 会割裂且扩大范围；不选。
- C：新做完整消息中心页面。属于独立功能点（MSG 前端），本点不做；不选。

**结论**：选 A。TD-577 原句包含的系统消息展示文案拆到消息中心 UI 待办，避免 APV-05B 范围膨胀。

### D7 后端新增接口的审计与错误口径

- **A（选）**：`cc-candidates` 是只读查询，成功不写审计；拒绝沿用现有 `school.approval.cc.denied` 拒绝审计（`action=list_cc_candidates`），错误码沿用 404 `APPROVAL_NOT_FOUND`、403 `APPROVAL_CC_FORBIDDEN`、409 `APPROVAL_ALREADY_DECIDED`；`q`/`limit` 参数由 FastAPI 校验（`q max_length=50`、`limit 1–50`），Pydantic 层 422 不写自定义审计。详情/响应新增字段均为可选/默认值，旧客户端向后兼容。
- B：候选接口不写拒绝审计。与现有 `PUT /cc` 越权拒绝留痕口径不一致，不选。
- C：新建独立权限码给候选查询。读接口无需新权限，复用 `school.approval.todo` 与按单编辑资格即可；不选。

**结论**：选 A。

## 3. 选择结论汇总

- 采用 D1-A / D2-A / D3-A / D4-A / D5-A / D6-A / D7-A。
- **对 spec/design 的影响**：只做增量补充，不改既有状态机、不改表结构、不改 PUT 写入语义；实现完成后在 `docs/design.md` §4.5 落地注记补两个新增只读字段与 `cc-candidates` 端点，在 `docs/tech-debt.md` 更新 TD-577（剩余系统消息页面拆出）。
- **需用户确认的高风险点**：
  1. 新增后端只读端点 `GET /school/approvals/{id}/cc-candidates` 及详情 `can_edit_cc`、抄送人 `display_name`（涉及审批数据可见范围与权限判定复用）；
  2. 本点不建消息中心页面，系统消息展示文案拆到后续消息中心 UI 功能点；
  3. 超时配置入口采用独立路由 `/settings/approval-types` + 菜单项，而不是审批中心页内页签。

## 4. 实现顺序

按「数据 → 接口 → 界面」：

1. **数据层**：无迁移、无新表。复用 `users / user_roles / role_permissions / approvals / approval_cc_recipients`。
2. **后端服务与接口（TDD 红→绿）**：
   - 抽共用 `can_edit_approval_cc(...)`（提交人；KB 需 `school.kb.approval`；LEAVE 需 `school.approval.leave` 且本单指定审批人；终止需 `school.approval.account_termination`），让 `replace_cc_recipients` 与详情/候选接口共用；
   - `_cc_recipients` 批量带出 `display_name`（同租、避免逐行查询）；`ApprovalCcRecipientView/Response` 加 `display_name`；
   - 详情响应加 `can_edit_cc`（按当前登录人计算）；
   - 新增 `list_cc_candidates(session, tenant_id, request_id, actor_id, actor_permissions, q, limit)` 与 API `GET /school/approvals/{request_id}/cc-candidates`：校验顺序与 PUT 一致（404 → 非 PENDING 409 → 非编辑者 403 写 `school.approval.cc.denied` `action=list_cc_candidates`），候选按 display_name 排序、包含匹配、`has_more` 按 `limit+1` 判断；终止单额外过滤终止审批权限；
   - 测试：`tests/test_approval_cc_candidates_unit.py`（筛选/limit+1/姓名空值/转义 `%_` 如需）或服务层单测；`tests/integration/test_approval_apv05b.py`（权限矩阵、跨租 404、终态 409、候选资格、详情 `display_name`/`can_edit_cc`、PUT 响应含姓名）；`test_route_permission_manifest_unit.py` 路由权限清单更新；`test_bare_sql_scope_guard_unit.py` 如新增裸 SQL/豁免同步。
3. **api-client**：
   - `ApprovalRequestView` 补 `leave_request_id/account_termination_request_id`（若现缺则顺带对齐）；
   - `ApprovalStepView` 补 `reminded_at/escalated_at`；`ApprovalCcRecipientView`；`ApprovalDetailView.cc_recipients/can_edit_cc`；
   - 类型：`ApprovalListQuery { limit, cursor, type_code?, status? }`、`ApprovalCcCandidateView`、`ApprovalTypeConfigView`、`ApprovalTypeConfigUpdateInput`；
   - 方法：`listTodo/listDone` 透传筛选；新增 `listCc`、`replaceCc`、`listCcCandidates`、`listApprovalTypeConfigs`、`updateApprovalTypeConfig`；
   - 测试：`approvals.test.ts` 补 URL/query 编码、方法与响应解析。
4. **前端纯逻辑**：
   - `approval-logic.ts` 增加：类型/状态筛选选项（状态仅三个终态）、查询参数构造（过滤空值）、`approvalTypeName`/展示名、超时配置校验（返回字段级错误）、配置错误消息兜底（`APPROVAL_TIMEOUT_CONFIG_INVALID`/`APPROVAL_CONFIG_REASON_INVALID`）、`shortUserId` 回退；
   - 单测：`approval-logic.test.ts` 覆盖筛选选项/参数/校验边界（1、720、720/721、升级=提醒、理由空白/200/201）。
5. **界面**：
   - `ApprovalsView.vue`：三页签 + 每页签筛选/游标/失败横幅；空文案区分「待办/已办/抄送」；筛选变更重置游标；mock testid 命名稳定（`approval-filter-type-${tab}`、`approval-filter-status-${tab}`、`approval-page-info-${tab}`）。
   - `ApprovalDetailDrawer.vue`：抄送人区块（姓名、空态、「编辑抄送」按 `can_edit_cc`）、编辑弹窗（远程搜索候选、多选最多 20、当前抄送人回显、保存/PUT/403/409/422 处理、成功后 `changed` 与详情刷新）、步骤催办/升级 tag 与「不会自动过期」提示。
   - `ApprovalTypeSettingsView.vue` + `router/index.ts` + `AdminLayout.vue`：新路由/菜单/权限；配置表格 + 编辑弹窗 + 校验与刷新。
6. **E2E 与全栈**：
   - `e2e/helpers/approval-mock.ts` 扩展有状态 mock：`type_code/status` 筛选、`/cc` 列表、PUT `/cc`、`cc-candidates`、详情 `cc_recipients/display_name/can_edit_cc`、步骤超时字段、`/school/approval-types` GET/PUT；
   - `e2e/admin-approvals.spec.ts` 补三页签/筛选/抄送展示与编辑/LEAVE 指定审批人入口/终态只读/超时 tag/403 兜底；新增 `e2e/admin-approval-types.spec.ts` 补权限菜单/路由守卫/配置修改/校验/后端 422；
   - 全栈 E2E（若本机/CI 栈可用）：在既有业务链补一条「提交人设抄送 → 抄送人抄送页签可见详情 → 详情显示姓名与超时配置页修改」链；按既有全栈测试约定不新起一套栈。

## 5. 测试策略

- **单元**：服务层共用判定函数（四种类型/提交人/指定审批人/非指定教师/终态）、候选过滤与 `limit+1`、`q` 匹配/通配符转义、姓名空值；api-client query 序列化；approval-logic 筛选与配置校验；错误码兜底文案。
- **集成（真实 PG/Redis 等既有测试栈）**：新端点权限矩阵（同租提交人/类型审批人/LEAVE 指定与非指定/普通 todo 用户/跨租/无 todo 平台账号）、候选只返回 active + 持 todo（终止另需终止权限）、排除提交人、终态 409、404 不泄露跨租、拒绝审计与成功无审计副作用、详情 `can_edit_cc` 与 `display_name`、PUT 返回姓名、旧字段兼容。
- **业务场景**：Given 提交人创建 PENDING 单并 PUT 抄送 → 抄送人 `GET /approvals/cc` 可见且详情可见姓名、`can_edit_cc=false`、审批 403；系统消息（如有现成消息列表端点）可读出 `sender_id=null/template_code=APPROVAL_CC_ADDED`；超管 PUT 配置后 GET 反映新值且有审计。断言数据库状态、审计、消息、响应字段，不只断言 200。
- **E2E（mock）**：上述界面验收逐条覆盖，含筛选请求参数断言、筛选变更重置页码、远程搜索防抖/请求参数、编辑弹窗保存载荷 `{user_ids}`、失败时状态不被本地污染、配置页权限与 422 处理。
- **E2E（全栈）**：一条审批抄送 + 配置链，按现有全栈套件与 CI 触发路径决定是否纳入；若运行环境缺依赖，按仓库先例在 PR 里说明并以 mock E2E + 后端集成/业务测试作为门禁证据。
- **评估/性能**：不适用（无 AI/检索/高并发链路）；不做 k6。

## 6. 预判技术债

- **候选搜索能力有限**：`cc-candidates` 仅按 `display_name` 子串匹配、最多 50 条、无拼音/工号/部门搜索与游标分页；学校规模大时需输入更多字符缩小范围。实现时登记 TD（编号按 `docs/tech-debt.md` 续号）：后续按姓名/拼音搜索或复用统一用户目录接口。
- **系统消息展示文案拆分**：原 TD-577 中「系统消息展示文案」不在 APV-05B 落地，实现时更新 TD-577 并拆分余项到消息中心前端功能点。
- **无数据库变更**：不新增迁移，不触碰既有 APV-05 表结构与 RLS。

## 7. 高风险确认

本点包含审批数据可见范围/权限判定复用的后端增量接口（`cc-candidates`、详情 `can_edit_cc`、抄送人 `display_name`），按 `AGENTS.md` §11 需用户确认后再编码。请确认：

1. 同意新增上述只读后端接口/字段，并采用 D2-A（候选清单远程搜索、只下发 id + 姓名）？
2. 同意本点不做消息中心页面，系统消息展示文案拆到后续消息中心 UI（D6-A）？
3. 同意超时配置入口做成独立路由 `/settings/approval-types` + 菜单项（D5-A）？