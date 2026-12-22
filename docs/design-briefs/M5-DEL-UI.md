# M5-DEL-UI 账号删除/撤权查询与前端（TD-567）设计简报

> 对应：`docs/requirements.md` ACCOUNT-DEL-01（管理员撤销登录权限）；`docs/spec.md` §3.4.1（删除与撤权流程、申诉、冻结）；`docs/design.md` §4.5（账号删除/撤权）；`docs/milestone.md` §8 M5 范围「B 端人员/审批中心页面；C 端个人中心」。
> 关联台账：TD-567（本功能点）、TD-570（自定义角色默认权限）、TD-561/TD-563（反馈答复，不在本点）、TD-586（evals pillow CVE）。
> 本点补齐 DEL-01/02/03/04/05 已完成后端主链路的查询接口与 B/C 端页面（含申诉/冻结/解冻/申诉复核与审批中心的终止审批决定），**不新增数据库迁移、不新增权限码、不改状态机、不改匿名化 worker、不改现有写接口契约**。

| 项 | 内容 |
|---|---|
| 日期 | 2026-12-22 |
| 状态 | 用户已确认（4 个高风险点，2026-12-22）；已合并（PR #230 → squash `cdbbf7b`，PR CI 与 main push CI 全绿，独立审查 0 Blocker / 0 Major / 5 Minor 已处置） |
| 关联功能点 | M5-DEL-UI：账号删除/撤权 C 端自助与进度查询 + B 端管理页 + 审批中心终止审批决定 + 管理端人员/账号状态文案 |
| 计划分支 | `feature/20261222-m5-del-ui` |
| 验收引用 | `docs/spec.md` §3.4.1、`docs/design.md` §4.5、`docs/milestone.md` §8 M5、TD-567 |

## 1. 目标与验收

### 1.1 目标

1. **C 端「账号删除/保留期」页面**：新增 `/account-termination` 页面（Vant H5），作为当前登录用户在账号删除/撤权全流程中的自助入口与进度页：
   - 进度展示：调用本点新增 `GET /campus/account-termination/me`，按 `created_at DESC, id DESC` 游标分页（默认 20，最大 50）返回**当前用户作为被处理人（subject_user_id = 当前用户）**的全部申请；展示当前进行中申请卡片（状态、进入保留期时间、保留期截止时间、冻结中/申诉中提示）与历史记录（驳回原因、完成时间、加载更多）。
   - 自助提交删除：持 `campus.account_termination.request` 且当前没有进行中申请时显示「申请删除账号」表单：理由可选（去首尾空白后 ≤500 字）、二次确认（明确告知审批通过后进入 5 天只读保留期、可申诉、到期后删除/匿名化不可恢复），提交带 `Idempotency-Key`（打开表单/确认时生成，提交重试复用，关闭重开重新生成）；成功后刷新进度并提示。
   - 保留期申诉：状态为 `RETENTION_READONLY` 且持 `campus.account_termination.appeal` 时显示「提交申诉」表单（理由必填 1–500 字），调用既有 `POST /campus/account-termination/appeal`（带 `Idempotency-Key`），成功后刷新；`APPEALED`/`FROZEN`/`RETENTION_READONLY` 分别给出清晰的中文状态与说明，不让用户重复提交。
   - 保留期只读账号仍可打开该页（后端已有仅放行 GET 与 `/campus/account-termination/appeal` 的门禁）；无任一权限时页面显示无权限提示且不发查询请求。
2. **B 端「账号删除/撤权」管理页**：管理端新增 `/account-terminations` 页面与侧边菜单（菜单/路由按 `anyPermissions` 显示：`school.account_termination.request` / `school.account_termination.freeze` / `school.account_termination.appeal` 任一）：
   - 列表：调用本点新增 `GET /school/account-terminations`（支持 `status` 与 `initiator_type` 筛选、`limit 1–50` 默认 20、不透明游标分页），显示申请人（被处理账号）姓名/类型/短 ID、发起方式（本人申请/管理员发起）、状态、发起人、创建时间、保留期截止时间；不显示登录名、学号/工号、邮箱、手机号、身份证等敏感字段。
   - 详情：调用本点新增 `GET /school/account-terminations/{id}`，展示状态、申请理由、保留期起止、冻结/申诉时间、操作时间线（事件类型、时间、操作人显示名、理由）；跨租/不存在统一 404；不返回删除证明的 MinIO 对象键、范围哈希等内部证据字段。
   - 发起撤权/删除：持 `school.account_termination.request` 时显示「发起撤权/删除申请」弹窗：远程搜索同租 active 非本人候选（本点新增 `GET /school/account-terminations/subject-candidates`，只返回 `id + display_name + user_type`）、理由必填 1–500 字、二次确认；带 `Idempotency-Key` 调用既有 `POST /school/account-terminations`，成功后关闭并回到列表第一页刷新。
   - 状态操作（沿用既有写接口，不新增写契约）：
     - `PENDING_APPROVAL`：只展示「等待审批中心处理」提示（审批决定在审批中心完成，见目标 3）。
     - `RETENTION_READONLY` 且持 `school.account_termination.freeze`：显示「冻结」按钮，弹窗填写必填理由（1–500 字），调用 `POST /school/account-terminations/{id}/freeze`（带 `Idempotency-Key`），确认后刷新详情/列表。
     - `FROZEN` 且持 `school.account_termination.freeze`：显示「解冻复核」按钮，弹窗填写必填理由（1–500 字）与 `extend_days`（0–30 整数，默认 0，说明正数会顺延保留期截止日），调用 `POST /school/account-terminations/{id}/unfreeze`。
     - `APPEALED` 且持 `school.account_termination.appeal`：显示「复核申诉」按钮，弹窗选择 `maintain`（维持，恢复保留期倒计时）或 `revoke`（撤销，账号恢复 active）+ 必填理由（1–500 字），`revoke` 需二次确认，调用 `POST /school/account-terminations/{id}/appeal-review`。
     - 所有操作失败保留弹窗内容并展示服务端 `detail.message`（错误码兜底），成功后刷新详情与列表；无对应权限不显示按钮、只做只读。
3. **审批中心补齐 ACCOUNT_TERMINATION 审批决定**：
   - 管理端 `ApprovalDetailDrawer` 支持 `ACCOUNT_TERMINATION` 类型：增加「账号删除/撤权信息」区块（被处理账号显示名、发起方式、申请理由；不展示登录名等原始标识）；`decideGate` 映射权限 `school.approval.account_termination`；通过确认文案明确「通过后账号立即退出登录并进入 5 天只读保留期，到期后删除/匿名化，不可撤销」；驳回沿用 1–500 字必填理由；通过/驳回调用既有审批接口，不新增接口。
   - 审批列表筛选已支持该类型，本点仅补详情展示与决定门禁；其他类型行为不变。
4. **管理端账号状态文案**：`account-logic.ts` 的 `ACCOUNT_STATUS_LABELS` 增加 `retention_readonly: "保留期只读"`（fail-safe，绝不显示为「启用」；用于权限账号列表/账号详情抽屉等所有 `statusLabel` 调用处），补单测；并确认人员档案相关页面若渲染该状态时不显示为未知。
5. **`api-client` 与前端纯逻辑**：新增 `account-termination.ts`（既有提交/申诉/冻结/解冻/申诉复核 + 新增只读查询/候选方法及类型）与 `termination-logic.ts` / `campus-termination-logic.ts`（状态元数据、操作门禁、理由校验、错误文案、幂等键、候选搜索参数），补单测。

### 1.2 目标端接口（仅新增 4 个只读端点）

| 方法与路径 | 运行时权限（tenant） | 说明 |
|---|---|---|
| `GET /campus/account-termination/me?limit=&cursor=` | 任一：`campus.account_termination.request`、`campus.account_termination.appeal` | 只查 `subject_user_id = 当前用户` 的申请；游标 `(created_at,id)` 倒序；返回 `{items, next_cursor}`；每项含 `id/status/initiator_type/retention_start_at/retention_end_at/freeze_started_at/appeal_submitted_at/created_at/reject_reason/events[]`；`events[]` 仅 `event_type + created_at`（不返回操作人、冻结理由、管理员备注、审批载荷）；`reject_reason` 仅取 `rejected` 事件理由；只读成功不写审计 |
| `GET /school/account-terminations?status=&initiator_type=&limit=&cursor=` | 任一：`school.account_termination.request`、`school.account_termination.freeze`、`school.account_termination.appeal` | 同租列表；`status`/`initiator_type` 仅接受合法枚举（非法 422 `ACCOUNT_TERMINATION_FILTER_INVALID` 信封）；`limit 1–50` 默认 20；游标非法 422 `ACCOUNT_TERMINATION_CURSOR_INVALID`；`items` 含 `id/status/initiator_type/subject_user_id/subject_display_name/subject_user_type/requested_by/requested_by_display_name/retention_end_at/created_at`；姓名按同租 `users` 批量查询，缺失/匿名化为 null；不返回登录名/邮箱/学号/工号/身份证 |
| `GET /school/account-terminations/{termination_id}` | 同上 | 同租详情；含列表字段 + `reason/approval_request_id/freeze_started_at/freeze_reason/appeal_submitted_at/updated_at/events[]`；`events[]` 含 `event_type/created_at/actor_id/actor_display_name/reason`（`anonymized` 事件 actor 为 null；操作人/被处理人缺失或匿名化时姓名 null）；`proof` 仅返回 `generated_at/backup_expiry_at`（可为 null），**不返回 `evidence_object_key`、`scope_hash`、`deletion_scope_json`**；跨租/不存在 404 |
| `GET /school/account-terminations/subject-candidates?q=&limit=` | `school.account_termination.request` | 同租 `status='active'`、排除当前操作者；`q` 去空白后 ≤50 字（service 校验，超长 422 `ACCOUNT_TERMINATION_CANDIDATE_QUERY_INVALID` 信封）；`display_name` 子串匹配并转义 `\ % _`；排序 `display_name ASC NULLS LAST, id ASC`；`limit+1` 判断 `has_more`；返回 `{items:[{id, display_name, user_type}], has_more}`，不下发登录名/邮箱/学号/工号/手机号；成功不写审计 |

- 新端点必须使用 `require_permission` 或其「任一权限」依赖（在依赖函数上登记 `__rbac_permissions__` 供路由权限清单测试读取，沿用 `school_approvals.py` 的动态审批入口先例）；静态路径 `/subject-candidates` 放在动态 `/{termination_id}` 之前。
- 不修改既有 5 个写接口的请求/响应模型；既有 `AccountTerminationView` 响应保持兼容。

### 1.3 对照验收

- **C 端进度查询**：Given 当前用户是被处理人（无论本人申请还是管理员发起），When 打开 `/account-termination`，Then 只返回自己的申请（同租但他人的申请不出现、跨租不泄漏），显示状态、保留期截止日、冻结/申诉提示与事件时间线；加载失败显示重试，加载更多失败保留已有记录。
- **C 端自助删除**：Given 持 `campus.account_termination.request` 且无进行中申请，When 填可选理由并二次确认提交，Then 请求带 `Idempotency-Key`，成功后进入 `PENDING_APPROVAL` 并刷新进度；已有进行中申请时前端不重复提供提交入口，后端仍会 409 兜底；无权限账号看不到提交入口，直连页面显示无权限且不发 `/me` 请求。
- **C 端保留期与申诉**：Given 当前用户 `status=RETENTION_READONLY` 且持 `campus.account_termination.appeal`，When 打开页面并填写必填理由提交申诉，Then 调用既有申诉接口转 `APPEALED` 并刷新；无申诉权限只读显示说明不显示表单；只读账号仍能完成 GET 查询与申诉；页面不展示管理员冻结理由等内部信息。
- **B 端列表/详情权限与分页**：Given 持任一管理操作权限，When 进入 `/account-terminations`、按状态筛选并翻页，Then 请求带正确 `status/limit/cursor`，行数据无登录名/邮箱/学号/工号/身份证；无任一权限：菜单不显示、直连路由 403 页、后端 403；跨租申请详情 404。
- **B 端发起申请**：Given 持 `school.account_termination.request`，When 搜索候选并提交管理员撤权申请，Then 候选只含同租 active 非本人（不含跨租/停用/本人），显示名匹配正确、不含敏感字段；理由为空/超 500 字前端拦截；提交带幂等键，成功后刷新列表第一页；唯一超管/已有进行中申请等后端 409 按服务端 message 提示且保留弹窗。
- **B 端冻结/解冻/申诉复核**：Given 状态与权限满足，When 分别在详情弹窗提交冻结（理由必填）、解冻复核（理由 + `extend_days` 0–30）、申诉复核（`maintain`/`revoke` + 理由，`revoke` 二次确认），Then 调用对应既有接口、成功后状态与时间线更新；权限不足不显示按钮、后端仍 403；状态已变化（409）展示服务端 message，不误改本地状态。
- **审批中心终止审批**：Given 持 `school.approval.account_termination` 且审批单为 `ACCOUNT_TERMINATION/PENDING`，When 打开审批详情，Then 显示被处理账号显示名、发起方式、申请理由；通过需确认且提示不可撤销/5 天保留期，驳回必填 1–500 字理由；调用既有审批接口后审批单与终止申请状态、审计、站内信按既有业务测试通过；无该权限不显示通过/驳回按钮。
- **管理端状态文案**：Given 账号状态为 `retention_readonly`，Then 管理端任一使用 `statusLabel` 的位置显示「保留期只读」，不显示「未知状态」或「启用」。
- **敏感字段**：所有新增只读响应及列表/详情 UI 均不出现登录名、邮箱、手机号、学号/工号、身份证、MinIO 对象键、范围哈希、密码/令牌等字段。

### 1.4 明确不做（本点边界）

- 不新增/修改表结构、迁移、RLS、索引；不改 `POST /campus/account-termination`、`POST /school/account-terminations`、申诉/冻结/解冻/申诉复核接口的状态机与返回形状。
- 不新增权限码、不改内置角色默认权限映射（TD-570 单独评估）；不改认证/会话/只读门禁实现。
- 不写匿名化 worker / 到期删除任务；不开放删除证明下载或证据查看入口（仅详情返回生成时间与备份到期时间）。
- 不修改审批中心原有 KB/LEAVE 展示与操作；不做审批中心以外的第二套审批动作入口（管理页只给「去审批中心」提示）。
- 不做消息通知深链、不做实时推送/轮询自动刷新（进入页面与操作成功后刷新；状态变化可通过消息中心查看）。
- 不做账号删除申请的撤销（当前后端无撤销接口）、不做管理员批量撤权、不做候选按学号/工号/拼音搜索、不做导出。
- 不顺手关闭 TD-561/TD-563/TD-586/TD-584/TD-585 等既有台账项；TD-567 在实现合并后回写「已完成」。

## 2. 候选方案与选择

### D1 页面归属与路由结构

- **A（选）**：
  - C 端新增独立路由 `/account-termination`（「账号删除与保留期」页面），首页增加入口按钮，按 `campus.account_termination.request` 或 `campus.account_termination.appeal` 任一权限显示；页面自身再做权限检查，无权限不发请求。
  - B 端新增独立路由 `/account-terminations` 与侧边菜单「账号删除/撤权」，按 `school.account_termination.request` / `school.account_termination.freeze` / `school.account_termination.appeal` 任一权限显示；扩展管理端路由 `meta.anyPermissions` 与 `AdminLayout` 菜单项的 `anyPermissions`（保留既有单 `permission` 行为不变），路由守卫与菜单共用同一判定。
  - 审批决定只在审批中心（`ApprovalDetailDrawer`）完成，管理页不重复提供通过/驳回按钮。
- B：把管理入口塞进「人员管理」/「权限账号」页签。人员页需要 `school.personnel.view`，只持终止权限的角色进不去；权限账号页只覆盖教师/校管账号，漏掉学生；且列表/筛选/操作会与人员页耦合。不选。
- C：所有终止操作都做成弹窗挂在首页。首页不适合承载历史列表、筛选、分页和多个状态动作；不选。

**结论**：选 A。新页面独立、权限清晰；`anyPermissions` 是对既有单权限菜单的最小通用扩展，可复用于后续多权限页面。

### D2 C 端状态查询接口形状

- **A（选）**：`GET /campus/account-termination/me?limit=&cursor=`，权限为 `campus.account_termination.request` 或 `campus.account_termination.appeal` 任一；只按 `subject_user_id = 当前用户` 查询（覆盖本人自提与管理员发起的申请），游标 `(created_at,id)` 倒序；响应 `{items, next_cursor}`；每项返回状态/关键时间/最小事件时间线/`reject_reason`（仅 `rejected` 事件理由），不返回操作人、冻结理由、内部备注；不新增按申请 id 的 C 端详情端点，列表已含页面所需全部信息。
- B：只返回「当前进行中申请」单条，不返回历史。用户被驳回后看不到记录与原因，也无法区分新申请与旧记录；不选。
- C：C 端复用 B 端 `GET /school/account-terminations/{id}` + 前端按 `subject_user_id` 过滤。需要给 C 端用户授 B 端权限或信任前端过滤，跨越租户/权限边界且会暴露管理员操作人/冻结理由；不选。

**结论**：选 A。本人只读最小字段，权限沿用既有 C 端权限码，不新增码、不做跨角色数据暴露。

### D3 B 端列表与详情接口形状

- **A（选）**：`GET /school/account-terminations` 提供 `status`、`initiator_type` 筛选与游标分页（默认 20、最大 50）；`GET /school/account-terminations/{id}` 返回详情与完整事件时间线；读权限为 `school.account_termination.request` / `school.account_termination.freeze` / `school.account_termination.appeal` 任一（不把审批权限 `school.approval.account_termination` 混入管理页，审批人通过审批中心详情查看）；姓名按同租一次批量查询 `users.display_name`，缺失/匿名化返回 null，前端回退短 ID；列表/详情不返回登录名/邮箱/学号/工号/身份证、不返回删除证明对象键/范围哈希/删除范围 JSON。
- B：列表返回全部字段（含 `reason/freeze_reason/appeal` 等）以供表格展示。列表数据过重，且理由/管理员备注不适合在列表层扩散；不选。
- C：不新增列表接口，复用审批列表按类型筛选。审批列表只覆盖已提交审批单，缺少 `RETENTION_READONLY` 后续状态、冻结/申诉与到期结果，且没有请求者/冻结理由等操作时间线；不选。
- D：列表只返回 id，前端逐行查详情。N+1 且表格无法辨认账号；不选。

**结论**：选 A。列表最小字段、详情按需展开；读权限按「操作角色任一」而不是单一 `request` 权限，避免只被授予冻结或申诉复核权限的角色进不了页面。

### D4 B 端发起申请的账号选择

- **A（选）**：新增只读 `GET /school/account-terminations/subject-candidates?q=&limit=`，权限 `school.account_termination.request`；同租 `status='active'`、排除本人；`q` 去空白后 ≤50 字，对 `display_name` 做转义子串匹配（`\ % _`）；按 `display_name ASC NULLS LAST, id ASC`；`limit` 1–50 默认 20，`limit+1` 返回 `has_more`；只返回 `id + display_name + user_type`；成功不写审计。
- B：复用 `GET /school/personnel`。该接口要求 `school.personnel.view` 且数据范围常只覆盖本人/部分人员，只持终止权限的角色选不到全部账号；不选。
- C：弹窗手填目标用户 UUID。管理员无法可靠获得 UUID，容易填错且体验不可用；不选。
- D：只在人员管理页每行加「发起撤权」按钮。覆盖不到管理员账号（权限账号页）且依赖 `school.personnel.view`；不选。

**结论**：选 A。与 M5-MSG-UI 收件人候选接口同构；新增只读端点、最小字段、沿用 `school.account_termination.request` 权限，不新增权限码/迁移。

### D5 写操作入口与幂等键策略

- **A（选）**：
  - 所有写动作复用既有端点（自助提交、申诉、管理员发起、冻结、解冻、申诉复核），后端状态机与审计为唯一边界；前端只按状态 + 权限码控制按钮可见性（体验层门禁）。
  - 每个弹窗打开时生成一个 `Idempotency-Key`（如 `term-<uuid>`），同一弹窗内失败重试复用同键，关闭/成功后重新生成；提交中禁用按钮防双击。
  - 理由校验统一按 Unicode 码点计数（与后端 `len()` 同口径）：管理员发起/冻结/解冻/申诉复核/申诉必填 1–500 字；C 端自助删除可选、≤500 字；`extend_days` 0–30 整数。
  - 所有操作失败时保留弹窗与输入，优先展示服务端 `detail.message`，再按错误码兜底（如 `ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS`、`ACCOUNT_TERMINATION_SAAS_REVIEW_REQUIRED`、`IDEMPOTENCY_KEY_REUSED` 等）。
- B：每次点击重新生成幂等键。网络超时重试可能重复提交/状态冲突；不选。
- C：前端不传 `Idempotency-Key` 让后端用随机键。后端现有接口强制校验该头，且失去重试幂等语义；不选。

**结论**：选 A。与 M5-MSG-UI 发消息弹窗一致。

### D6 审批中心终止审批决定与展示

- **A（选）**：在 `approval-logic.ts` 将 `ACCOUNT_TERMINATION` 加入 `SUPPORTED_TYPE_CODES`/`DECIDE_PERMISSION_BY_TYPE`（权限 `school.approval.account_termination`，补缺失权限提示文案）；`ApprovalDetailDrawer` 新增终止申请摘要区块（从审批 `payload` 快照读取 `subject_display_name`、`initiator_type`、`reason`、`subject_user_id`，只展示姓名/发起方式/理由，不展示登录名等原始标识）；通过确认文案补充 5 天保留期/到期删除/不可撤销警告，驳回沿用现有必填理由校验；不新增接口、不改审批状态机。
- B：在终止管理页直接放通过/驳回按钮。未绑定审批步骤/审批人门禁的上下文（审批中心已有动态审批人校验），容易产生绕过审批流的第二入口；且与 TD 交付口径「审批详情复用既有审批中心展示」不符；不选。
- C：仅展示终止审批单但不给通过/驳回。管理员仍需用接口审批，流程仍断；不选。

**结论**：选 A。复用既有 `approvals` 通过/驳回接口及后端权限/审批人校验，只补前端门禁与展示。

### D7 管理端 `retention_readonly` 状态文案

- **A（选）**：`account-logic.ts` 的 `ACCOUNT_STATUS_LABELS` 增加 `retention_readonly: "保留期只读"`；未知状态仍回退 `未知状态（xxx）`；补充单元测试覆盖新文案与未知状态 fail-safe；管理页状态展示复用该纯函数（权限账号列表/账号详情抽屉等）。
- B：在页面模板里每处就地加 if。分散且易漏；不选。
- C：把 `retention_readonly` 归到「启用」。严重误导管理员以为账号正常可用；不选。

**结论**：选 A。只改纯逻辑与单测，不触碰后端。

### D8 权限门禁实现（不新增权限码）

- **A（选）**：新增两个轻量 FastAPI 依赖函数（分别用于 C 端 `me` 与 B 端管理读接口），运行时用 `ensure_any_permission(principal, (...), request, realm="tenant")` 校验；在函数对象上登记 `__rbac_permissions__` 供路由权限清单测试读取；C 端还需确认 `principal.realm == "tenant"` 且 `tenant_id` 非空；路由文件按既有 `TerminationError → HTTPException` 信封返回。
- B：新增 `school.account_termination.view` / `campus.account_termination.view` 权限码并给内置角色补授权。需要新增迁移/更新角色矩阵/全端权限同步，扩大本点迁移面；且 TD-567 未要求新码；不选。
- C：直接复用单一 `school.account_termination.request` 给全部管理读接口。只被授予冻结或申诉复核权限的角色进不了页面，权限设计不完整；不选。
- D：允许仅登录即可访问管理列表（不加权限依赖）。违反 RBAC 与路由权限清单门禁；不选。

**结论**：选 A。最小权限码变更（0 新码），与 `school_approvals.py` 既有「任一权限」实现保持同一套路由清单校验方式。

### D9 前端错误/空态/分页交互

- **A（选）**：与 M5-MSG-UI 一致：B 端表格每页 20 条游标栈（上一页/下一页/当前页），筛选变化重置游标栈与页码；失败保留旧行并显示「数据可能不是最新」横幅 + 重试；空态区分「暂无账号删除/撤权申请」。C 端采用「加载更多」追加历史；当前进行中卡片失败时单独展示重试；所有状态/动作文案走纯函数，未知状态显示原码并标注未知，不默认「正常」。C 端首页入口与页面内无权限状态明确。
- B：无限滚动自动加载。桌面表格与移动端都不利于失败重试/测试稳定性；不选。
- C：前端一次拉全量。后端最大 50 且无全量接口；不选。

**结论**：选 A。

## 3. 选择结论汇总

- 采用 **D1-A / D2-A / D3-A / D4-A / D5-A / D6-A / D7-A / D8-A / D9-A**。
- **对 spec/design 的影响**：增量补充 `docs/design.md` §4.5（新增 4 个只读端点、B/C 页面与审批中心终止展示、`anyPermissions` 菜单/路由说明、状态文案）；`docs/test-plan.md` 补 BS-30 及 TD-567 证据；`docs/tech-debt.md` 将 TD-567 标「已完成」并按需登记本点新发现；更新 `docs/handoff.md` §1 与 README「当前状态」。不改状态机/表结构/权限目录。
- **需用户确认的高风险点（详见 §7）**：
  1. 新增 4 个只读端点（C 端本人进度、B 端列表/详情、管理员发起候选），沿用既有权限码任一授权，不新增权限码/迁移；B/C 端响应严格最小字段，不返回登录名/邮箱/学号/工号/身份证、冻结理由（C 端）/删除证明对象键。
  2. C 端做独立的账号删除/保留期页（提交、进度、申诉）；B 端做独立的账号删除/撤权管理页（筛选、详情、发起、冻结、解冻、申诉复核）；审批决定只在审批中心补齐，不另开第二入口。
  3. 管理端 `anyPermissions` 菜单/路由门禁与 `retention_readonly` 文案（显示「保留期只读」，不误判为启用）；新增管理员候选接口同样仅返回 id/显示名/类型，最多 50 条、不含敏感字段。
  4. 写操作全部复用既有接口与幂等键策略；不改后端状态机/审计/只读门禁；本点不处理 TD-570 自定义角色默认权限与「保留期只读且 must_change_password=true 时前端首登改密跳转」边缘问题（后者登记 TD）。

## 4. 实现顺序

按「数据 → 接口 → api-client → 纯逻辑 → 界面 → 测试」，TDD 红→绿：

1. **数据层**：无迁移、无新表。复用 `account_termination_requests`、`account_termination_events`、`deletion_proofs`、`users`、`approval_requests`。
2. **后端读服务与接口**：
   - `app/termination/service.py`：新增 `list_my_terminations`（按 subject、keyset 游标、批量加载 events 并组装最小 C 端视图/`reject_reason`）、`list_terminations`（status/initiator_type 筛选、keyset、批量查 subject/requested_by 显示名与 user_type）、`get_termination_detail`（同租、events+actor 显示名、proof 时间字段）、`list_termination_subject_candidates`（active 非本人、ilike 转义、排序、limit+1）；复用纯函数校验/游标编解码；只读成功不写审计；跨租/不存在 404；`TerminationError` 新增筛选/游标/候选超长错误码。
   - `app/api/account_terminations.py`：新增四个只读路由与 Pydantic 响应模型；登记任一权限依赖（`__rbac_permissions__`），静态 `subject-candidates` 路由置于 `/school/account-terminations/{termination_id}` 之前；既有 5 个写接口保持原样。
   - 测试：新增 `backend/tests/integration/test_account_termination_ui_api.py`（权限任一/无权限 403、C 端仅本人与跨租隔离、字段最小化/无敏感字段、列表筛选/游标/非法参数 422、详情事件与 proof 字段过滤、候选 active/非本人/转义/limit+1/超长 422、成功不写审计、既有写接口回归）与 `backend/tests/business/test_bs_m5_termination_ui.py`（管理员发起→审批通过→保留期只读→C 端 `/me` 可见→申诉→B 端复核→恢复 active；以及冻结/解冻/保留期计算主链）；更新 `test_route_permission_manifest_unit.py` 若需覆盖任一权限声明。
3. **`api-client`**：
   - 新增 `frontend/packages/api-client/src/account-termination.ts`：类型（`TerminationStatus`、C/B 视图、候选、列表响应等）与方法 `getMyAccountTermination`、`listSchoolAccountTerminations`、`getSchoolAccountTermination`、`listTerminationSubjectCandidates`（新）、`submitSelfAccountTermination`、`submitSelfAccountTerminationAppeal`、`submitAdminAccountTermination`、`freezeSchoolAccountTermination`、`unfreezeSchoolAccountTermination`、`reviewSchoolAccountTerminationAppeal`（写方法均支持 `Idempotency-Key`）；`index.ts` 导出；新增 `account-termination.test.ts` 覆盖 URL/query 编码、头、请求体、响应解析。
4. **前端纯逻辑**：
   - `apps/admin/src/termination-logic.ts`：状态元数据（9 档中文标签与 tone，未知状态原码）、发起方式/事件类型标签、`canFreeze/canUnfreeze/canReviewAppeal` 门禁、`validateTerminationReason`（码点 1–500 / 可选 ≤500）、`extendDaysError`（0–30 整数）、错误文案、幂等键生成、候选请求参数；单测 `termination-logic.test.ts`。
   - `apps/campus/src/campus-termination-logic.ts`：状态元数据与说明、进行中/可申诉/可重新申请判定、理由校验、错误文案、幂等键、摘要/时间展示；单测 `campus-termination-logic.test.ts`。
   - `apps/admin/src/account-logic.ts`：`ACCOUNT_STATUS_LABELS.retention_readonly = "保留期只读"`，更新 `account-logic.test.ts`。
   - `apps/admin/src/approval-logic.ts`：`ACCOUNT_TERMINATION` 加入 `SUPPORTED_TYPE_CODES` 与 `DECIDE_PERMISSION_BY_TYPE`、缺失权限提示标签、通过确认/成功文案、终止审批摘要解析纯函数；更新 `approval-logic.test.ts`。
5. **界面**：
   - 管理端 `views/AccountTerminationsView.vue`：筛选、表格、游标栈、失败横幅/重试、空态、详情抽屉（`AccountTerminationDetailDrawer.vue`）、发起弹窗（远程搜索候选/理由/确认/幂等键）、冻结/解冻/申诉复核弹窗（理由/`extend_days`/决策与二次确认）；`router/index.ts` 添加 `/account-terminations`（`anyPermissions`）；`AdminLayout.vue` 菜单支持任一权限并加入口。
   - 管理端 `components/ApprovalDetailDrawer.vue`：增加 `ACCOUNT_TERMINATION` 摘要区块；`approval-logic.ts` 解除「暂不支持」门禁。
   - C 端 `views/AccountTerminationView.vue`：当前进行中状态卡片/说明、历史记录列表与加载更多、自助删除表单与确认弹窗、保留期申诉表单与刷新、无权限/空态/错误重试；`router/index.ts` 添加 `/account-termination`；`HomeView.vue` 增加「账号删除与保留期」按钮（任一权限显示）。
   - 前端路由守卫扩展 `anyPermissions`（仅管理端需要；保持 `permission` 原行为）。
6. **E2E（mock）**：
   - 新增 `frontend/e2e/helpers/termination-mock.ts` 有状态 mock：C 端 `/me`、提交、申诉；B 端列表筛选/游标/详情/候选搜索/发起/冻结/解冻/申诉复核；审批中心终止单详情与通过/驳回；captures 记录请求次数、幂等键、payload。
   - 新增 `frontend/e2e/admin-account-terminations.spec.ts`：菜单任一权限可见/无权限路由 403、列表筛选/分页/失败重试、发起候选搜索与校验/成功、详情时间线、冻结/解冻/申诉复核按钮按权限与状态显示、错误提示与幂等重试。
   - 新增 `frontend/e2e/campus-account-termination.spec.ts`：首页入口按权限显示、无权限零请求、无进行中申请提交与确认/成功刷新、保留期只读状态/申诉/只读提示、驳回原因与历史加载更多、失败重试、不显示内部信息。
   - 更新 `frontend/e2e/admin-approvals.spec.ts`：终止审批类型展示摘要、权限门禁、通过确认/驳回理由校验与请求断言；更新权限账号/人员相关 E2E 的 `retention_readonly` 文案断言（若已有夹具）。
   - 全栈 E2E：一条管理员发起→审批通过→C 端只读+申诉→B 端复核链路（环境允许时）；否则按 APV-05B/MSG-UI 先例在 PR 说明，以 mock E2E + 后端集成/业务为门禁证据。

## 5. 测试策略

- **单元**：状态/事件/发起方式标签（9 档 + 未知原码）、门禁矩阵（状态 × 权限）、理由码点边界（空/1/500/501/emoji）、`extend_days`（-1/0/30/31/小数）、错误文案回退、`retention_readonly` 文案、审批 `decideGate` 终止类型、api-client URL/头/体。
- **集成（真实 PG/Redis 等既有测试栈）**：4 个新读端点的权限任一/无权限 403、跨租隔绝/404/不泄漏姓名、C 端只返回本人（含管理员发起）、列表筛选/游标翻页/非法参数 422、候选 active 非本人/`%_\` 转义/空显示名排序/`limit+1`/只含三字段、详情事件与 proof 字段白名单、不返回敏感字段、成功不写审计；既有写接口与审批接口回归。
- **业务场景**：完整主链（管理员发起→审批通过→会话撤销+保留期只读→C `/me` 可见截止日→C 申诉→B 申诉复核维持/撤销→恢复 active 或回保留期；冻结/解冻顺延保留期；DB 状态、事件、审计、站内信对账）；管理员唯一超管/重复申请 409 不产生脏状态。
- **E2E（mock）**：覆盖 §1.3 每条验收与错误/空态/权限状态；请求参数、幂等键复用、按钮隐藏、无权限零请求。
- **E2E（全栈）**：环境允许时跑一条端到端链路；按既有先例记录结果或说明环境限制。
- **评估/性能**：不涉及 AI 评估/k6。

## 6. 预判技术债

- **候选搜索能力有限**：管理员发起候选只按 `display_name` 子串、最多 50 条、无拼音/学号/工号/部门搜索与游标分页；与 TD-584 同源，按台账续号登记（复查时点：M5 收尾评审或租户活跃用户 > 2,000 时）。
- **C 端只读且首登未改密边缘**：后端对 `retention_readonly` 跳过首登改密门禁，但 `/auth/me` 未暴露只读态，前端守卫在 `must_change_password=true` 时仍会把用户导向改密页（写操作被 403），可能无法直接进入 `/account-termination`。本点不改认证契约，实现时按台账续号登记 TD（复查时点：M5 收尾评审前）。
- **C 端不展示管理员冻结理由**：出于最小暴露，C 端只显示「人工复核中」状态；若后续业务要求向本人展示冻结原因，需要单独评审文案与内容安全，不在本点开放。
- **无实时推送**：页面不轮询/不 WebSocket，状态变化依赖用户刷新/重进或消息中心；如后续需要实时进度再评估。
- **无迁移/无新权限码**：不触碰表结构、RLS、GRANT、权限目录与默认角色映射；TD-570 保持开放。

## 7. 高风险确认

本点涉及账号删除/撤权（高风险账号处置）的查询接口、多权限页面入口、管理员发起候选及审批动作前端入口，按 `AGENTS.md` §11 需用户确认后再编码。请确认：

1. 同意新增 4 个只读接口，沿用既有权限码的「任一权限」门禁，不新增权限码/数据库迁移；且列表/详情/C 端返回严格最小字段（不返回登录名、邮箱、手机号、学号/工号、身份证、冻结理由给 C 端、删除证明对象键/范围哈希），见 D2-A/D3-A/D4-A/D8-A？
2. 同意 C 端新增独立页「账号删除与保留期」（首页入口按任一 C 端终止权限显示，支持自助提交、进度/历史、保留期申诉）；B 端新增独立页「账号删除/撤权」（列表筛选/详情时间线/发起申请/冻结/解冻/申诉复核，操作按状态与权限码显示），见 D1-A/D5-A/D9-A？
3. 同意审批中心的账号删除/撤权审批决定只在这里补齐（显示摘要 + 通过确认警示 + 驳回理由校验），管理页不另设通过/驳回入口；管理端账号状态 `retention_readonly` 显示「保留期只读」，见 D6-A/D7-A？
4. 同意本点不改后端状态机/审计/只读门禁，写动作全部复用既有接口并统一弹窗幂等键策略；管理员候选只返回同租 active 非本人的 `id + 显示名 + 类型`（最多 50 条，无分页）；「保留期只读且首登未改密」边缘问题登记 TD 不在本点顺手改认证，见 D4-A/D5-A/§6？

确认后我将创建功能分支 `feature/20261222-m5-del-ui`，按 §4 顺序以 TDD 实现并跑受影响测试/业务场景/静态门禁，完成后再走独立审查与 PR 流程。

## 8. 实现结果与偏离（2026-12-22）

- **实现范围**：§1.1 的 4 个只读端点、`api-client` 4 查 + 6 写方法、管理端 `/account-terminations` 页面与详情/发起/操作弹窗、审批中心 `ACCOUNT_TERMINATION` 摘要/警示/门禁、管理端 `retention_readonly` 文案、C 端 `/account-termination` 页面与首页入口均已完成；沿用既有 5 个写接口与权限码，无迁移、无状态机/只读门禁改动。
- **文件命名/拆分**：简报 §4 设想的 `campus-termination-logic.ts` 实际为 `apps/campus/src/termination-logic.ts`；`AccountTerminationDetailDrawer.vue` 拆为 `TerminationDetailDrawer.vue` + `TerminationSubmitDialog.vue` + `TerminationActionDialog.vue`，职责更单一；行为与接口不变。
- **实现细节**：
  - B 端列表采用游标栈上一页/下一页/当前页/刷新当前页，筛选变化清空游标栈回第 1 页；失败保留旧行并挂「数据可能不是最新」横幅（附带服务端消息）+ 重试；首屏失败空态「加载失败，请点击重试」，与 D9-A 一致。
  - 任一权限依赖先做快路径校验，未通过再按单个权限码调用 `ensure_any_permission` 写拒绝审计，避免多权限码拼接超过 `audit_logs.resource_id` 64 字符导致 500；沿用 `school_approvals._approval_actor` 先例。
  - 管理员发起/操作弹窗每个弹窗打开生成一个 `term-<uuid>` 幂等键，失败重试复用、关闭重开重新生成；`revoke` 决策在提交前额外弹 `ElMessageBox` 二次确认；C 端自助提交在提交前弹 Vant `showConfirmDialog` 二次确认（告知强制退出/5 天只读/不可恢复），确认后失败重试仍复用同一 `cterm-<uuid>` 幂等键。
  - 管理员候选搜索仅 `display_name` 子串、最多 50 条、无分页，边缘问题登记 TD-587；保留期只读且 `must_change_password=true` 首登改密跳转登记 TD-588。
- **本地验证**：后端新增 `tests/integration/test_account_termination_ui_api.py` 3 + `tests/business/test_bs_m5_termination_ui.py` 3，与既有 `tests/integration/test_account_termination.py` 合计 23 passed；路由权限清单/SQL 守卫/终止单测通过；ruff `app tests scripts alembic`、mypy `--no-incremental app tests`、`alembic check` 通过；bandit 本机未安装，交 PR security CI。前端 `pnpm typecheck`、`pnpm build`、`pnpm test:unit`、lint/format 通过；Playwright mock E2E 新增 `admin-account-terminations.spec.ts` 9 + `campus-account-termination.spec.ts` 6、`admin-approvals.spec.ts` 新增 2，加 `admin-menu-permissions.spec.ts` 3 合计 **42 passed**。
- **未做/限制**：不开放删除证明下载/证据查看、管理页第二套审批入口、实时推送、批量撤权、按学号/工号/拼音搜索；未新增全栈 E2E（以 mock E2E + 后端集成/业务作为门禁证据）；TD-570 保持开放。
- **独立审查（2026-12-22）**：通过 — 0 Blocker / 0 Major / 5 Minor。审查后已处置：补候选 `\` 转义、`NULLS LAST` 与 C 端非法游标 422 集成断言；修正 `test-plan.md` BS-30 写接口回归措辞；`terminationUserLabel` 空名回退统一为前 8 位短 ID；管理端路由守卫空 `anyPermissions` 视为无权（fail-closed）；清理 `.zcode/tmp/`（bandit 交 PR security CI）。剩余管理端 E2E 详情失败重试与 proof 时间非空展示覆盖缺口登记 TD-589；完整审查记录见 `docs/review-log.md`。
- **合并与 CI（2026-12-22）**：PR #230 → squash `cdbbf7b`（mergedAt 12:24:56Z，最终 head `d246187`）。PR CI 全绿：backend run `51047085110` 46m9s（`2744 passed / 52 skipped`；app/rbac 80.00%、app/auth 82.50%、app/tenant 81.25%、app/audit 66.67% 门槛全过；ruff 通过、`alembic check` 无新操作）、frontend+e2e run `51047085000`（1m2s / 3m36s）、secrets-and-deps run `51047084998` 35s。main push CI 全绿：backend run `51056811752` 58m54s（`2744 passed / 52 skipped`，覆盖率门槛全过）、frontend run `51056811728`（53s / 3m52s）、security run `51056811733` 33s。远端与本地功能分支已删，测试栈容器与 `.zcode/tmp/` 临时文件已清理。
