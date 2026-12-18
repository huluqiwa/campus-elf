# M5-LEAVE-01-02 — 请假后端闭环（学生提交/撤回 + 审批人通过/驳回）实现前设计简报

| 项 | 内容 |
|---|---|
| 日期 | 2026-12-18 |
| 状态 | 已确认并实施（2026-12-18 用户确认；本地实现与门禁通过，待独立审查/PR CI） |
| 关联功能点 | M5 首个功能点：LEAVE-01（学生请假草稿/提交/撤回）+ LEAVE-02（审批/驳回/只读预览）+ APV-03（请假审批） |
| 验收引用 | `docs/spec.md` §3.8 APV-01/APV-03（:442-455）、§3.9 LEAVE-01/02（:456-469）；`docs/state-machines.md` §6（:163-181）、§7（:185-203）；`docs/design.md` §4.5（:254-264）、§5.10（:656-678） |
| 前置决策 | 2026-12-18 用户确认：**A12 评测先挂起，进入 M5**（挂起不等于达标，不改金标/阈值/分母/旧报告） |
| 本点明确不做 | C 端/B 端请假页面（下一功能点）；站内信/SMTP/outbox 通知；24h 提醒/48h 升级；多步审批；审批附件表；账号删除；`/leave` 导航解开（仍按 TD-543 等前端页面+路由契约） |

## 0. 现状核对（读代码与文档得到的事实）

- 审批引擎现有最小集（M3 KB-02 / TD-286）：
  - 表：`approval_types`、`approval_requests`、`approval_steps`、`approval_actions`（`backend/app/db/models/approval.py`）；无 `approval_attachments`。
  - 请求只支持单步审批；`approval_steps` 只有动作时落地的 `acted_by`，**没有目标审批人列**；`approval_requests` 只有 KB 专用的 `document_version_id`。
  - `app/approval/service.py` 的 `submit_request` / `decide_request` / `cancel_request` 已具备行锁、PENDING 校验、驳回理由必填、自批复用 `evaluate_self_approval`；但 `school_approvals.py` 的 approve/reject 端点硬绑定 `school.kb.approval` 并直接调用 `decide_version_approval`，只能处理 `KB_DOCUMENT`；`cancel` 端点硬绑定 `school.kb.upload`。
  - `GET /school/approvals/todo|done|{id}` 挂 `school.approval.todo`，列表与详情是**租户级全量**口径（KB 的既有 D5 决策）。
- 请假侧目前**净新增**：`leave_requests` / `leave_status_history` 两表不存在，后端无 leave 模型/服务/路由/测试；`backend/app/api` 下无 leave 文件。
- 权限码已存在，无需改 RBAC 目录/种子：
  - C 端：`campus.leave.create`、`campus.leave.withdraw`（`student` 默认持有；`teacher` C 端不含）。
  - B 端：`school.approval.todo`、`school.approval.leave`（`teacher_b_end` 不默认持有，按 `rbac-matrix.md` 需超管显式授予）。
- 组织关系已具备：`classes.head_teacher_id` / `classes.counselor_id` 存的是 `users.id`（`app/db/models/org.py`）；`students` 有 `user_id`、`student_no`、`name`、`class_id`，可解析学生本人的档案与班级。
- 迁移 head：`a7b8c9d0e1f2`（M4-AI05 反馈）；新表迁移需沿用显式 GRANT + FORCE RLS + 租户策略（`tests/integration/test_rls_policy_coverage.py` 门禁）。
- 通知/outbox/超时任务均尚未建设，因此 spec 中「通知审批人/提交人」和 APV-05 超时提醒不在本点；本点先保证审批中心待办里能看见并处理请假单。

## 1. 目标与验收

### 1.1 目标

1. **学生请假主链（LEAVE-01）**：登录学生可创建草稿、编辑/删除草稿、提交、查看自己的请假列表/详情、撤回待审批申请；姓名/班级/学号从本人学生档案与班级关系服务端带出并快照，不信任前端伪造。
2. **请假审批（APV-03 + LEAVE-02）**：学生提交时从本班班主任/辅导员中选择审批人；审批人在 B 端审批中心通过/驳回（驳回理由必填）；通过后学生只能只读预览；审批记录含审批人、时间、理由、步骤与动作留痕。
3. **复用并小步扩展审批引擎**：审批类型增加 `LEAVE`；`/school/approvals/{id}/approve|reject` 按审批类型分发到 KB 或请假处理器；KB 现有行为、权限与测试不回归。
4. **安全与可追溯**：全部租户隔离 + FORCE RLS；跨租一律 404；动作行锁防并发双结论；每次状态流转写 `leave_status_history` 与审计；审批人只能处理分配给自己的请假单，且必须持 `school.approval.leave`。

### 1.2 本点验收（全部断言数据库状态与副作用，不只断言 HTTP 状态）

| 编号 | 验收内容 |
|---|---|
| M5-LEAVE-A1 | 学生创建草稿/提交：无 `campus.leave.create` → 403；未分班或档案资料缺失 → 提交时报字段级 422；缘由 strip 后不足 50 字 → 422；起止日期非法/天数不一致 → 422；姓名、班级、学号以服务端档案快照落库（伪造字段被忽略/拒绝） |
| M5-LEAVE-A2 | 草稿生命周期：DRAFT 可编辑（PATCH）与删除（DELETE）；非本人/跨租 404；非 DRAFT 编辑/删除 → 409；删除后记录不存在但审计保留 |
| M5-LEAVE-A3 | 提交：DRAFT → PENDING，生成 `leave_status_history`（DRAFT→PENDING）、`approval_requests(LEAVE, PENDING)`、`approval_steps`（目标审批人=所选班主任/辅导员，单步）、`approval_actions(submit)`；重复提交 → 409 |
| M5-LEAVE-A4 | 审批人校验：学生只能选本班 `classes.head_teacher_id` 或 `classes.counselor_id` 对应的账号，否则 422；提交成功后该审批人的 `/school/approvals/todo` 能看到该请假单，其他未分配教师看不到请假待办/详情 |
| M5-LEAVE-A5 | 通过：审批人需同时满足「是该单目标审批人」+ 持 `school.approval.leave` + 非提交人；通过后请假单 `APPROVED`、审批单 `APPROVED`、`decided_at`/步骤/动作留痕、审计写入；重复或并发第二个动作 → 409，只产生一个最终动作 |
| M5-LEAVE-A6 | 驳回：理由缺失/空白 → 422；填写后可驳回，请假单 `REJECTED`、理由落入审批单/步骤/动作；非目标审批人或无权限 → 403 并写拒绝审计 |
| M5-LEAVE-A7 | 撤回：仅提交人可撤回自己的 PENDING 单；撤回后 `WITHDRAWN` + 审批单 `CANCELLED`；撤回后再审批 → 409；非本人/跨租 404 |
| M5-LEAVE-A8 | 通过后只读：APPROVED 再编辑/删除/提交/撤回 → 409；学生 GET 详情可见审批人、时间、结果、理由，不能看到他人请假 |
| M5-LEAVE-A9 | 兼容与隔离：KB 审批原有集成/业务测试全绿；新表 FORCE RLS，跨租查询/审批全部 404/不可见；审批中心 `todo/done/detail` 对 LEAVE 按指定审批人收口，KB 维持原租户口径 |
| M5-LEAVE-A10 | 审计：草稿创建/编辑/删除、提交、撤回、通过、驳回、拒绝/越权尝试均有对应审计事件（资源 id、操作者、结果，理由脱敏/截断至既有 500 字上限）；无明文敏感信息 |

**尚未闭环的 spec 验收**：通知（站内信/邮件）、超时提醒/升级、附件元数据、B/C 端页面均不在本点；在对应 M5/MSG/UI 功能点完成后才宣称完整 LEAVE-01/02、APV-01/03 达标。

## 2. 候选方案

### D1 功能点切分

- **方案 A（推荐）：一个后端垂直切片，LEAVE-01 + LEAVE-02 + APV-03 一起交付**。
  - 做法：新迁移 + `app/leave` 服务与 C 端路由 + 审批中心按类型分发（先落 LEAVE 处理器）+ 后端测试；前端页面另开下一功能点。
  - 优点：从学生提交到审批人通过/驳回一次闭环，业务场景可端到端验证；不会出现「能提交但没人能批」的半成品；审查面集中在后端。
  - 缺点/成本：单个 PR diff 较大（迁移、服务、路由、审批分发、测试）；需要仔细保护 KB 审批回归。
  - 风险：审批中心分发改动可能影响 KB 现有 403/409 语义；用既有 KB 集成/业务测试作回归门禁。
- 方案 B：拆成 LEAVE-01（学生提交/撤回）与 LEAVE-02（审批）两个 PR。
  - 优点：每个 PR 更小。
  - 缺点：第一点合并后 PENDING 请假单无法被处理，审批中心可能展示无法动作的待办；第二点还要改一次同样的审批引擎与权限口径，交接成本高。
- 方案 C：连同 C/B 端页面一起做。
  - 缺点：页面、路由、mock E2E 与迁移/权限/状态机混在一个 diff，审查面过大；不选。

### D2 审批单与请假单的关联方式

- **方案 A（推荐）：沿用 KB 的显式列模式**。
  - 做法：`approval_requests` 新增可空 `leave_request_id`（复合 FK `(leave_request_id, tenant_id) → leave_requests(id, tenant_id)`，部分唯一索引 `(tenant_id, leave_request_id) WHERE status='PENDING'` 兜底一单一活跃审批单）；`approval_steps` 新增可空 `approver_id`（目标审批人，KB 遗留为 NULL 仍走权限池；LEAVE 必填=所选班主任/辅导员）；`leave_requests` 补服务端快照列（`student_name`、`student_no`、`class_name`/`class_id` 快照等）及 `approval_request_id` 查询用关系（或反向查 `approval_requests.leave_request_id`，二者只保留一种事实来源，推荐只存 `approval_requests.leave_request_id`，避免双写）。
  - 优点：有数据库级 FK/唯一约束与 RLS 可审查；与现有 `document_version_id` 同构，迁移和回滚简单；不动 KB 数据。
  - 缺点/成本：将来第三种删除/撤权类型会再加列；后续 APV-01 完整版可能需要统一抽象（登记 TD）。
  - 风险：低；需更新 `design.md` §4.5 字段说明。
- 方案 B：一次改造成多态 `subject_type + subject_id`，迁移 KB 数据。
  - 优点：长期结构统一。
  - 缺点：要改审批引擎全部查询、回填 KB 历史并重跑大量回归；超出首个 M5 点范围，风险高。
- 方案 C：只在 `payload_json` 记录 leave_id，不建 FK。
  - 缺点：无数据库级唯一/同租约束，并发双提交与跨租校验全靠应用层，不符合本仓库“唯一约束兜底”的既有纪律。

### D3 审批中心的权限与可见性

- **方案 A（推荐）：按类型分发，LEAVE 按「目标审批人 + 权限码」收口，KB 保持现状**。
  - 做法：`/school/approvals/{id}/approve|reject` 先锁定/读取审批单 → 按 `type_code` 分发：`KB_DOCUMENT` 沿用 `school.kb.approval` + 上传者禁自批；`LEAVE` 要求 actor 是 `approval_steps.approver_id` 且 `principal.has_permission("school.approval.leave")`（无权限时按既有 `auth.permission.denied` 口径写拒绝审计并 403），再调用 `app/leave` 状态迁移与 `app/approval/service` 动作落库。`GET /school/approvals/todo` 对 LEAVE 过滤 `approver_id = 当前用户`，`detail` 对 LEAVE 仅目标审批人可见，`done` 对 LEAVE 只返回当前用户有动作的单；KB 查询口径不变。`cancel` 仍只服务 KB（LEAVE 由 C 端撤回端点调用引擎 `cancel_request`，B 端 cancel 命中 LEAVE 返回 409 `APPROVAL_TYPE_UNSUPPORTED`）。
  - 优点：不向无关审批人泄露请假理由等个人信息；符合 spec「学生选择班主任/辅导员」「班主任/辅导员需 B 端审批权限」；KB 不回归。
  - 缺点/成本：审批中心读接口需要按类型处理可见性（服务层多一个分支）；测试需覆盖 KB 原租户口径 + LEAVE 分配口径。
  - 风险：如果先做权限检查再做类型判断，可能让无 `school.approval.todo`/无 leave 权限的人拿到不同错误码；实现顺序固定为「租户→单存在→类型支持→类型权限→业务状态」，并写测试锁定。
- 方案 B：所有 `school.approval.todo` 持有者都能看全部请假单与详情，仅动作时校验审批人/权限。
  - 缺点：请假缘由可能含健康等敏感信息，泄露给非分配教师；不选。
- 方案 C：新增独立的 `/school/leaves/{id}/approve|reject` 端点，不改审批中心分发。
  - 缺点：与 design §5.10 统一审批中心契约冲突，后续删除审批还要再接一遍；不选。

### D4 审批人选择与提交校验

- **方案 A（推荐）：只校验组织关系，权限在审批动作时校验**。
  - 做法：提交时解析学生 `students.class_id` → `classes.head_teacher_id/counselor_id`，`approver_id` 必须等于其中之一；`student_name/student_no/class_name` 服务端快照；不要求所选审批人此刻已有 `school.approval.leave`，审批时无权限 403。
  - 优点：符合「审批人由组织关系确定」；不把 RBAC 配置状态暴露给学生；管理员后补授权即可让旧单可批。
  - 缺点/成本：若班主任/辅导员一直未被授 `school.approval.leave`，学生会提交成功但单子无法审批（待办可见但动作 403）；后续可在 UI/管理端提示。
  - 风险：登记 TD 跟踪「审批人无权限导致滞留」的运营提示/前置校验优化。
- 方案 B：提交时同时校验所选审批人已有 `school.approval.leave`，无权限返回字段级 422。
  - 优点：不会产生无法审批的单。
  - 缺点：学生无法控制学校 RBAC 配置，且组织关系已确定的请假被卡死在提交端；权限收回后旧单也会有同样问题，不能根治。不选。

### D5 草稿端点、字段与删除语义

- **方案 A（推荐）**：
  - 路由增补：`POST /campus/leaves`（创建 DRAFT，可只传部分字段）、`GET /campus/leaves`（本人列表）、`GET /campus/leaves/{id}`（本人详情/只读预览）、`PATCH /campus/leaves/{id}`（编辑 DRAFT）、`DELETE /campus/leaves/{id}`（物理删除 DRAFT）、`POST /campus/leaves/{id}/submit`（完整校验后 DRAFT→PENDING + 建审批单）、`POST /campus/leaves/{id}/withdraw`（PENDING→WITHDRAWN + 审批单 CANCELLED）。
  - 校验：提交时 `reason.strip()` 长度 ≥50 且 ≤1000；`start_date`、`end_date` 合法且 `end_date >= start_date`；`days` 为正整数且等于 `(end_date - start_date).days + 1`（不一致字段级 422 `LEAVE_DAYS_MISMATCH`）；未分班/缺少学号姓名/审批人不在本班班主任-辅导员二选一 → 字段级 422；草稿阶段仅做格式/外键等可保存校验，不强制完整。
  - 删除：DRAFT 物理删除 `leave_requests` 及级联 `leave_status_history`（此时尚无审批单）；写审计 `campus.leave.draft.deleted`；重复删/非本人/跨租 404。
  - 优点：完整覆盖 spec「草稿可编辑/删除、提交、撤回、通过后只读预览」；不伪造额外状态。
  - 缺点/成本：比 design §5.10 现有 3 条路由多 4 条，需要回写 design 路由表；草稿允许部分字段，数据库列需可空、提交前校验补齐。
- 方案 B：只做 `POST /campus/leaves` 直接提交，不提供草稿编辑/删除。
  - 缺点：缺 spec §3.9 明确要求，验收不完整；不选。
- 方案 C：草稿软删除加 `DELETED` 状态。
  - 缺点：状态机与查询都要多处理一个终态，spec 未要求；不选。

### D6 幂等与并发

- **方案 A（推荐）：行锁状态机 + 请求幂等键 + 唯一约束兜底**。
  - 做法：所有请假/审批写操作使用 `with_for_update(..., populate_existing=True)` 锁请假单与审批单，复用 `decide_request`/`cancel_request` 的 PENDING 终态校验；`POST /campus/leaves`、`POST /campus/leaves/{id}/submit`、审批动作按现有全站约定接收 `Idempotency-Key`（同键同载荷重放原结果，同键不同载荷 409；实现前先对齐现有上传/反馈幂等 helper 的可复用部分）；同一请假单最多一个 PENDING 审批单由部分唯一索引兜底。
  - 优点：双击/网络重试不产生重复请假单或双最终动作；并发审批第二人拿到 409。
  - 缺点/成本：多一个幂等存储/唯一键的迁移与测试面（若复用现有 `idempotency_keys` 表则不需要新表）。
  - 风险：需确认现有 `idempotency_keys` 中间件是否可用；若当前只有局部实现，按 KB/ACADEMIC 先例用业务表唯一键兜底，不新建全局框架。
- 方案 B：仅靠行锁和状态机，不接收幂等键。
  - 缺点：创建/提交重复请求会产生重复 DRAFT 或重复提交错误，未满足 `state-machines.md` §11「所有写操作带 Idempotency-Key」；不选。

## 3. 选择结论（2026-12-18 用户已确认）

- 推荐：**D1-A（后端闭环整点，前端另开） + D2-A（显式 `leave_request_id` / `approver_id`） + D3-A（按类型分发、LEAVE 仅指定审批人可见） + D4-A（组织关系校验、动作时校验权限） + D5-A（草稿端点齐全、DRAFT 物理删除、服务端快照） + D6-A（行锁 + 幂等键/唯一约束）**。
- 为什么不选其他：拆两个 PR 会留下无法处理的待办；多态重构/页面混入扩大首个 M5 点风险；租户级可见请假理由有隐私风险；只校验动作权限会让无权限审批人产生滞留单（保留为已知取舍并登记 TD）。
- 是否需要改 spec/design：
  - **spec 不改**：实现既有 §3.8/§3.9 验收；通知、超时、页面、附件及对应验收明确顺延到后续 M5 功能点。
  - **design 需要回写**（实施 PR 中一并更新）：§4.5 补 `approval_requests.leave_request_id`、`approval_steps.approver_id`、`leave_requests` 快照列说明；§5.10 把 `/campus/leaves` 路由表补全为草稿/详情/编辑/删除/提交/撤回；注明审批中心按类型分发和 LEAVE 可见性口径。
  - **handoff/README/milestone**：记录「A12 评测挂起（非达标）→ 进入 M5」与本点状态。

## 4. 实现顺序与 TDD 测试清单

1. **数据/契约**：
   - 新迁移（基于 head `a7b8c9d0e1f2`）：创建 `leave_requests`、`leave_status_history`；`approval_requests` 加 `leave_request_id`（复合 FK + PENDING 部分唯一索引）；`approval_steps` 加 `approver_id`（复合 FK，可空）；所有新表 `tenant_id NOT NULL` + FORCE RLS + 只授予租户角色 + 显式 GRANT；更新 `app/db/models/approval.py`、新增 `app/db/models/leave.py` 并注册 `__init__`；`tests/integration/test_rls_policy_coverage.py` 自动覆盖新表。
   - 更新 `approval_types`：新增 `APPROVAL_TYPE_LEAVE = "LEAVE"`；`ensure_type` 按类型给中文名（请假审批），首次提交 get-or-create + SAVEPOINT 兜并发（沿用 KB 写法）。
2. **状态机与校验（先红→绿）**：
   - `app/leave/status.py`：DRAFT→PENDING→APPROVED/REJECTED；PENDING→WITHDRAWN；DRAFT→（编辑/删除）；其余非法流转 409；单测覆盖全部合法/非法边。
   - 校验器：缘由长度、日期顺序、`days` 与起止日一致、审批人属于本班班主任/辅导员、档案快照完整性；字段级 422 错误码。
3. **服务层**：
   - `app/leave/service.py`：草稿 CRUD（本人/同租/状态校验）、提交（事务内写 leave + 状态历史 + approval request/step/action + 审计）、撤回（行锁 + 状态历史 + `cancel_request` + 审计）、列表/详情（本人）；B 端审批通过/驳回复用 engine `decide_request` 后写 leave 终态/历史/审计；拒绝/越权写审计。
   - `app/approval/service.py`：保持 `submit_request`/`decide_request`/`cancel_request` 通用能力；新增类型查询/分发辅助，避免在引擎里复制业务状态机。
   - 审批人可见性查询：`list_todo`/`list_done`/`get_request_detail` 接收 viewer 信息按类型过滤（LEAVE 仅目标审批人，KB 保持原样）。
4. **接口/权限**：
   - `app/api/campus_leaves.py`（prefix `/campus`，realm tenant）：7 个 C 端端点，挂 `campus.leave.create`（创建/编辑/删除/提交/查看）与 `campus.leave.withdraw`（撤回）；仅当前用户本人数据。
   - `app/api/school_approvals.py`：approve/reject 去掉固定 `school.kb.approval` 依赖，改由服务按 type_code 校验对应权限并写拒绝审计；保留 KB 现有错误语义；`todo/done/detail` 接入类型可见性；`cancel` 对 LEAVE 返回 409。
   - 路由注册与 route manifest 同步；Pydantic 响应模型明确快照字段与审批信息。
5. **测试（先红→绿→重构）**：
   - [ ] 单元：请假状态机、字段校验、审批人解析、权限判定、快照构造。
   - [ ] 集成：迁移 up/down、RLS/跨租 404、同租双审批并发只成功一个、撤回与审批竞争、幂等重放/冲突、审计哈希链落库。
   - [ ] 业务场景：Given 学生草稿→提交，When 指定班主任在审批中心待办，Then 通过/驳回并断言 DB 状态/历史/动作/审计/只读；无权限/非目标审批人 403；非本班审批人 422；驳回缺理由 422；撤回后不可审批；KB 原有业务场景回归。
   - [ ] E2E：本点无页面，不做浏览器 E2E；下一 UI 点补 Playwright。
   - [ ] 评估/性能：无 AI 评估；补并发双审/重复提交的集成用例即可。
6. **静态门禁与审查**：`ruff` / `mypy` / `bandit` / `alembic check`；受影响测试子集 + 请假业务场景 + KB 审批回归；独立审查 staged diff（重点安全/租户/权限/状态机/审计）。
7. **文档回写**：design §4.5/§5.10、handoff §1、README「当前状态」、test-plan、review-log、tech-debt（TD-286 更新、D4 滞留风险新 TD）。

## 5. 测试策略

| 层级 | 内容 |
|---|---|
| 单元 | 请假状态机全边、字段与日期/天数校验、审批人二选一解析、快照字段、权限矩阵动作判定 |
| 集成 | Alembic 迁移/降级、RLS 与显式授权覆盖、跨租 404、行锁并发（双审/撤回-审批竞争）、幂等重放、审计与状态历史落库 |
| 业务场景 | 真实 PG/Redis 基础设施：学生草稿→提交→审批人待办→通过/驳回/撤回完整链路；覆盖 spec §3.9 验收与 KB 审批无回归 |
| E2E | 本点无前端页面，留给下一 UI 功能点 |
| AI 评估 | 不涉及 |
| 性能 | 并发提交/并发审批的基本竞态用例；不做压测 |

## 6. 预判技术债

| TD 编号 | 条目 | 处置 |
|---|---|---|
| TD-286 | 审批引擎仍缺附件表、多步审批、超时提醒/升级、通知/抄送、自批例外开关 | 本点只完成 LEAVE 类型、指定审批人单步、类型分发与审批中心可见性；其余保留在 TD-286，待 MSG/APV 后续点收口 |
| 新 TD（实施时登记） | 所选班主任/辅导员未持 `school.approval.leave` 时，学生仍可提交但单子暂时无法审批（D4-A 的取舍） | 已采纳；后续在 B 端审批权限配置提示/提交前提示中优化，不改变审批动作权限门禁 |
| 新 TD（实施时登记） | 审批关联用显式 `leave_request_id` 列，第三种审批类型落地前若改多态需迁移 | 已延后至 APV-01 完整版/删除审批点评审 |
| TD-543 | LEAVE 页面/导航成功展示口径未定 | 本点不解开 `/leave` 导航；下一前端点按 TD-543 处理 |

## 7. 高风险确认

- 是否属于高风险功能：**是**（鉴权、租户隔离、权限、状态机、草稿删除、敏感请假信息可见性）。
- 需要用户确认的点：
  1. 本点范围：只做后端请假闭环（学生提交/撤回 + 审批中心通过/驳回），不做页面、通知、超时、附件；同意推荐方案 D1-A 吗？
  2. 审批中心可见性：LEAVE 待办/详情仅分配给该生的班主任/辅导员可见，KB 维持原租户口径；同意 D3-A 吗？
  3. 审批人权限口径：只校验所选人是本班班主任/辅导员，真正审批时再要求持 `school.approval.leave`（无权限 403）；同意 D4-A 吗？
  4. 字段与草稿：姓名/班级/学号自动取学生档案快照，缘由 50–1000 字，天数必须与起止日期一致，DRAFT 可部分保存并可物理删除；同意 D5-A 吗？
  5. 是否接受实施 PR 同步回写 `design.md` 的审批字段与 `/campus/leaves` 路由表？
- 确认结论：**已确认（2026-12-18 用户确认 D1-A..D6-A，进入实施）**。

## 8. 审查对照

- 审查时重点验证：LEAVE 审批分发是否保持 KB 原有权限/错误语义；跨租/无权限/非分配审批人是否 fail-closed；并发双最终动作是否唯一；草稿删除/通过后只读是否被绕过；新表 RLS/GRANT/复合外键齐全；审计动作是否覆盖全部拒绝与状态流转；是否有伪造姓名/学号/班级或客户端直传审批人越权。
- 允许的偏差：仅在用户确认的方案内调整字段命名/错误码文案；若实现发现现有 `idempotency_keys` 机制不可复用，按方案 D6-A 的业务唯一键兜底并在 brief 更新差异，不得静默新增全局幂等框架。

## 9. 实施记录（2026-12-18）

- 迁移：`backend/alembic/versions/b9c2d4e6f8a1_m5_leave01_leave_approval.py`（revision `b9c2d4e6f8a1`，down_revision `a7b8c9d0e1f2`）；新表 + 新列均带 FORCE RLS/租户策略/GRANT、复合 FK、状态 CHECK 与幂等部分唯一索引。
- 实现：`app/db/models/leave.py`、`approval.py`；`app/leave/status.py`、`service.py`；`app/api/campus_leaves.py`；`app/api/school_approvals.py`（类型分发、LEAVE 可见性、cancel 409）；`app/approval/service.py`；`app/auth/principal.py`（`ensure_permission`、`ensure_any_permission`）；`app/rbac/routes.py`（动态路由声明元组）；`app/main.py` 路由注册。
- 实现中修复的真实缺陷：`update_draft` / `submit_leave` / `withdraw_leave` 在 `flush` 后读取被 `onupdate` 过期的 `updated_at` 触发 `MissingGreenlet`，已补 `session.refresh(leave)` 并纳入测试。
- 测试：`tests/test_leave_status_unit.py`（19 条状态机边）；`tests/integration/test_leave_approval.py`（13 条：草稿/幂等/校验/审批可见性与动作/撤回与并发/RLS/唯一索引/入口权限门禁/同键并发提交/撤回-审批竞争/游标分页/空白审批意见归一/未分班后清空旧班级快照）；`tests/business/test_bs_m5_01_leave_approval.py`（2 条端到端链路）；最终验证：请假相关+审批分离+状态机/守卫/路由/SoD 单测 65 passed；KB 审批集成/业务 + RLS 覆盖/隔离 39 passed。
- 独立审查首轮（2026-12-18）：1 Blocker（`delete(LeaveStatusHistory)` 裸 ORM 删除击穿数据范围守卫）+ 3 Major（审批动作入口先查库导致无权限账号可探测存在性/平台 realm 无审计；学生侧越权/冲突与 B 端 cancel 409 缺审计；同键并发提交不同请假单未捕获 `IntegrityError` 报 500）+ 9 Minor。修复：删除改为 DB 级联；审批动作入口先要求至少一种审批权限并恢复平台拒绝审计；学生侧与审批侧全部 403/404/409 路径补独立事务拒绝审计；提交整段捕获冲突后回读重放/409；驳回理由校验移回状态/自批检查之后；`days` 上界 366；快照清空旧班级；引擎校验类型-关联不变量；`list_todo` 按 type 收口；空白理由归一为 `None`；无 key 的 `IntegrityError` 不再误报幂等冲突；详情可见性按当前步骤/已参与步骤收窄。m8 留 TD-549，cancel 探测残余留 TD-550。
- 本地静态门禁：`ruff check app tests scripts alembic` 通过；`mypy app tests` 379 文件通过；bandit app/alembic 通过；`alembic check` 无漂移；迁移 `downgrade a7b8c9d0e1f2 → upgrade head` 回环通过。
- 独立复审第 2 轮（2026-12-18）：**0 Blocker / 0 Major / 4 Minor，通过**。4 Minor 全部处置：入口门禁改 `ensure_any_permission` 并统一拒绝审计动作（通用 `school.approval.denied`，LEAVE 保留 `school.leave.approval.denied`）；TD-550 扩围为 approve/reject/cancel 跨类型 404/403 差异；两个拒绝审计 helper 加 `flushed` 标志避免失败指标重复计数；迁移/模型补 `ck_leave_requests_days_max` 并补未分班清空快照集成用例。修复后上述 65+39 测试与静态门禁/迁移回环全通过。
- 文档回写：`docs/design.md` §4.5/§5.10、`docs/handoff.md` §1、`README.md`、`docs/test-plan.md` BS-27、`docs/tech-debt.md` TD-547..TD-550、`docs/review-log.md`。
- PR #208 CI 全绿（backend `50135193879` 40m31s / 2631 passed + 52 skipped、关键包覆盖率全过；secrets-and-deps `50135193875` 39s；`.gitleaks.toml` 精确放行测试幂等键假值），待合并。
- 差异说明：`approval_actions` 额外新增可空 `idempotency_key` 以支持审批动作幂等重放与同键异载荷 409；幂等键在业务表落键+请求指纹，不新建全局幂等表（D6-A 允许）。