# M5-APV-05 审批中心收尾（抄送/超时提醒升级/通知/筛选）设计简报

> 对应：`docs/spec.md` §3.4 APV-05；`docs/requirements.md` §3.4（审批记录/抄送/超时提醒升级/消息通知）；
> `docs/design.md` §4.5；`docs/state-machines.md` §6（PENDING/APPROVED/REJECTED/CANCELLED，不含 EXPIRED）；
> `docs/milestone.md` §8.1/§8.4 M5；`docs/tech-debt.md` TD-286/TD-568。
> 前序：KB-02 审批引擎最小集（PR #39）、M5-LEAVE（PR #199）、M5-DEL-01/02/03+APV-04（PR #218）、
> M5-DEL-04（PR #220）、M5-DEL-05（PR #222 → `ede8291`）已合并。
> 本点只做 **APV-05 后端（A 部分）**：抄送、按类型超时配置、超时扫描 worker、审批系统通知、待办/已办/抄送筛选。
> 审批中心前端三页签/抄送人选择/超时展示/配置界面归 APV-05B（新 TD）；附件元数据、多步审批、自批例外开关仍留 TD-286 拆分项。

| 项 | 内容 |
|---|---|
| 日期 | 2026-12-21 |
| 状态 | 已确认（2026-12-21 用户确认按 D1–D8 推荐方案执行）；已实现并合并（PR #224 → `fe0c7e5`，独立复审通过，PR CI 与 main push CI 全绿） |
| 关联功能点 | M5-APV-05 后端：审批抄送/超时提醒升级/通知/筛选 |
| 验收引用 | `docs/spec.md` §3.4 APV-05、`docs/design.md` §4.5、`docs/milestone.md` §8 M5 |

## 1. 目标与验收

### 1.1 目标

1. **抄送**：新建 `approval_cc_recipients` 表；审批单 PENDING 期间，提交人或该类型审批人可整体设置抄送人
   （`PUT /school/approvals/{id}/cc`，最多 20 人；**LEAVE 的“该类型审批人”仅指本单指定审批人**，不能仅凭类型权限；抄送人须持 `school.approval.todo`； Termination 抄送人还须持对应审批权限）；抄送人只读可见审批详情，不因抄送获得通过/驳回权；
   `GET /school/approvals/cc` 返回抄送给当前用户的审批单；详情响应增加抄送人列表。
2. **按类型超时配置**：`approval_types` 增加 `remind_after_hours`（默认 24）、`escalate_after_hours`（默认 48）；
   新增权限码 `school.approval.config`（默认只给校方超管）；`GET /school/approval-types` 与
   `PUT /school/approval-types/{code}` 可查看/调整三类审批的超时阈值，修改必须填理由并写审计。
3. **超时 worker**：新增 Arq 每 5 分钟 cron `process_approval_timeouts`：PENDING 单满 `remind_after_hours`
   给可审批人发一次催办；满 `escalate_after_hours` 给校方超管发一次升级提醒（无可用超管时按明确回退顺序降级）；
   每步每个阈值最多一次；单申请事务、`FOR UPDATE SKIP LOCKED`，异常隔离并计数。
4. **站内信通知**：消息域新增“系统通知”写入函数（消息发送者为系统，`sender_id=NULL`，不伪造管理员发送）；
   审批提交、通过/驳回、撤销、加抄送、抄送结果、超时催办/升级均写站内信（模板码 + 幂等键，尽量走既有 Email outbox）。
5. **筛选**：待办/已办/抄送列表增加可选 `type_code` 过滤；已办/抄送列表增加可选 `status` 过滤；非法值 422。
6. **审计**：新增抄送变更、超时配置修改、超时催办/升级审计及对应拒绝审计；沿用既有业务审批审计 action，不改名。

### 1.2 对照验收

- Given 提交人或该类型审批人（LEAVE 限本单指定审批人）在 PENDING 单上设置抄送人，When PUT 抄送列表，Then 抄送表落库、新增抄送人收到
  `APPROVAL_CC_ADDED` 系统站内信、写 `school.approval.cc.updated` 审计；抄送人可在 `GET /cc` 与详情看到该单，但不能审批。
- Given 已办结/已撤销审批单，When 修改抄送或重复越权/跨租修改，Then 409/403/404 且写拒绝审计，无抄送副作用。
- Given 校方超管把 LEAVE 的阈值改为 12/36 小时并填理由，When PUT 类型配置，Then `approval_types` 更新、写
  `school.approval.type.updated` 审计；非超管/无 `school.approval.config` 403 并写拒绝审计；非法阈值 422。
- Given PENDING 单已满 24 小时，When worker 运行，Then 可审批人各收到 1 条 `APPROVAL_TIMEOUT_REMINDER` 系统站内信，
  `approval_steps.reminded_at` 落库，写 `school.approval.timeout.reminded` 审计；同单下轮不重复发送。
- Given PENDING 单已满 48 小时（含首次扫描就已超 48 小时），When worker 运行，Then 升级收件人收到 1 条
  `APPROVAL_TIMEOUT_ESCALATED` 系统站内信，`escalated_at`（以及必要的 `reminded_at`）落库，写
  `school.approval.timeout.escalated` 审计；无可用收件人时仍落时间戳并写 `notified=false` 审计，不每轮刷审计/消息。
- Given 提交审批单，When 提交成功，Then 对应可审批人收到 `APPROVAL_TODO` 系统站内信；LEAVE/KB 通过/驳回后提交人收到
  `APPROVAL_APPROVED`/`APPROVAL_REJECTED`；撤销后原可审批人收到 `APPROVAL_CANCELLED`；终态后抄送人收到
  `APPROVAL_CC_DECIDED`；ACCOUNT_TERMINATION 的提交人/被处理人专用通知仍由 termination 域现有模板发送，不改不重复。
- Given 调用 `GET /approvals/todo|done|cc` 带合法/非法 `type_code`、`status`，Then 返回过滤后的分页结果；
  非法筛选值 422 `APPROVAL_FILTER_INVALID`，跨租/无权限 403/404，游标非法 400 `INVALID_CURSOR`。

### 1.3 明确不做（本点边界）

- 不做 EXPIRED 自动过期/自动转终态：超时只催办与升级，PENDING 单保持可用直至人工审批或提交人撤销。
- 不做审批中心前端页面/菜单/表单/类型配置 UI（APV-05B，另行开点）；`api-client` 仅保持向后兼容（新增字段可选）。
- 不做附件元数据表/上传；不做多步审批（仍单步）；不接 `approval.self_exception_enabled` 自批例外开关
  （仍恒 403，沿用 M3-KB-02 D3）；三项作为 TD-286 的拆分余项保留，不宣称 APV-01 完整版或 M5 验收关闭。
- 不改 `messages`/`message_threads` 表结构与既有普通发送规则；不给 C 端/B 端消息列表做 UI。

## 2. 候选方案与选择

### D1 系统通知如何落到站内信

- **A（选）**：在 `app/messaging/service.py` 新增 `create_system_message_in_session()`：
  消息 `sender_id=NULL`、`sender_platform_id=NULL`，线程为 `TENANT` 通道且 `created_by=NULL`（DB 既有
  `uq_messages_tenant_system_key` 与线程 CHECK 已支持）；校验收件人同租且 active；复用既有 Email outbox；
  审计写 `school.message.sent`，`actor_realm='system'`、`actor_id=None`，metadata 带 `system=True/template_code`。
- B：沿用“借一个 active 管理员当发送者”。单管理员租户/提交人停用时无法发，且伪造发送者语义；终止域已为此多次降级。
- C：另建 `approval_notifications` 表只做审批通知。绕开现有消息收件箱与 Email outbox，用户看不到站内信，不选。

**结论**：选 A。新增函数只允许审批域/超时 worker 这类系统模板调用，不暴露普通用户发系统消息的接口；
不改既有 `create_tenant_message_in_session`/`send_tenant_message` 行为。

### D2 抄送模型、设置方式与可见性

- **A（选）**：新表 `approval_cc_recipients(id, tenant_id, request_id, user_id, added_by, created_at, updated_at)`：
  唯一 `(tenant_id, request_id, user_id)`、复合 FK（request/user/added_by 带 tenant_id，RESTRICT/CASCADE 与既有表同口径）、
  FORCE RLS + 租户策略；`PUT /school/approvals/{request_id}/cc` 用 `user_ids` 整体替换（PUT 天然幂等 + 唯一约束 +
  审批单行锁），最大 20 个去重用户，仅 PENDING 可改，提交人或该类型审批人可改（LEAVE 仅限本单指定审批人）；新增项发系统站内信与审计。
  抄送人要求同租 active、非提交人；ACCOUNT_TERMINATION 类型还要求抄送人持
  `school.approval.account_termination`（避免借抄送看到敏感终止单）。
  **落地（独立审查 B1/Minor2/3/1 修订）**：端点 `PUT /cc` 对租户上下文放行，服务层判定资格（LEAVE 必须同时持
  `school.approval.leave` 且为 `approval_steps.approver_id=actor_id` 的指定审批人；其它类型按类型权限码）并把
  `school.approval.cc.denied` 写独立事务（含 404/403/409/422）；抄送人必须同租 active、非提交人且持
  `school.approval.todo`（否则对方收到通知也打不开审批中心），终止单另需 `school.approval.account_termination`；
  请求体 `user_ids` 必填（缺字段/非法 UUID 由 FastAPI 返回 422，不写自定义审计、不静默清空）。
  `GET /approval-types` 用独立 `_approval_config_reader`（缺 `school.approval.config` 写 `school.approval.type.denied`
  `action=view_config` 再 403），`PUT` 用 `_approval_config_editor`（`action=update_config`）；平台 realm 走统一权限门禁。
  非整数等 Pydantic 层非法请求体由 FastAPI 返回通用 422，不写自定义拒绝审计。
- B：新增单笔添加/删除端点。写入面更大（两套幂等/审计），且用户界面通常是一次勾选一批人后保存，整体替换更贴合。
- C：提交接口加 `cc_user_ids` 字段。要改 KB/LEAVE/DEL 三套已有提交契约与前端表单，跨三个域；本点先用独立端点，APV-05B 再在提交成功后调用。

**结论**：选 A。`GET /school/approvals/cc`（权限 `school.approval.todo`）按当前用户查抄送单；
详情可见性：KB 本来就租户级可见；LEAVE 增加“抄送人可读”；ACCOUNT_TERMINATION 仍要求类型权限（抄送不绕过）。
抄送人没有通过/驳回/撤销权（审批权限与状态机判定不变）。新增审计 `school.approval.cc.updated`；越权/跨租/非 PENDING
写 `school.approval.cc.denied`。响应详情新增 `cc_recipients`；`approval_steps` 视图新增 `reminded_at/escalated_at`。

### D3 超时阈值存储与配置入口

- **A（选）**：`approval_types` 增加 `remind_after_hours`（server_default 24）、`escalate_after_hours`（server_default 48），
  CHECK：1–720 的整数且 `escalate_after_hours > remind_after_hours`；存量行取默认值，新类型 `ensure_type()` 取默认值。
  新增权限码 `school.approval.config`（校方超管 `FULL_SCOPE_ROLES` 自动含；迁移对仍有权限记录的存量校方超管补授一次，
  不复活已清空角色）；`GET /school/approval-types` 列出三类（没有行的类型按默认值合成展示，不落库）；
  `PUT /school/approval-types/{code}`（code 仅三种已知类型）体 `{remind_after_hours, escalate_after_hours, reason}`，
  reason 1–200 字必填；成功 `ensure_type()` 后更新并发 `school.approval.type.updated` 审计；拒绝写
  `school.approval.type.denied`；非法阈值 422 `APPROVAL_TIMEOUT_CONFIG_INVALID`。
- B：放到 `public.system_settings` 平台全局配置。所有租户共用且只有平台可改，不符合“本校按类型可配”的校方治理诉求。
- C：另建 `approval_type_settings` 表。只多两个整数却多一张表/外键/RLS，收益低。

**结论**：选 A。超时配置是租户级治理配置，随 `approval_types` 走；配置修改留理由与审计，不引入平台跨租配置面。
`enabled` 仍由内部保证为 true，不额外开放停用开关（避免提交入口被误关）。

### D4 超时标记与 worker 实现

- **A（选）**：`approval_steps` 增加 `reminded_at`/`escalated_at`（timestamptz NULL，按步骤而非请求存，
  为将来多步审批留好位置）。新增 `app/approval/timeout.py::process_approval_timeouts`：
  平台连接列全部租户 → 每租户 `(request.created_at, request.id)` keyset 分页（每页 50）找 PENDING 且
  `(reminded_at IS NULL 且已到 remind 阈值) OR (escalated_at IS NULL 且已到 escalate 阈值)` 的当前步骤 →
  每单一租户事务 `FOR UPDATE SKIP LOCKED` 锁审批单并复核 PENDING/阈值 → 发通知、置时间戳、写审计 → 提交。
  满升级阈值时只发升级通知，并同时把未置的 `reminded_at` 与 `escalated_at` 置 now（避免补发过时催办）；
  无可用收件人也落时间戳并写 `notified=false` 审计（下一轮不重复扫描）。单申请失败回滚隔离计 `failed`；
  锁内已非 PENDING/刚被其他 worker 处理计 `skipped`。返回 `{tenants, candidates, reminded, escalated, skipped, failed}`。
- B：另建 `approval_timeout_notices` 表记录每次通知类型 + 唯一 `(request_id, step_no, kind)`。审计更显式，但多一张表，
  与步骤时间戳重复表达同一状态，且每轮查询要反连接；不选。
- C：用 Redis 键做过期调度（提交时投递延迟任务）。Redis 丢失/重启会丢提醒，且需要清理/重试队列，超出本点需要；不选。

**结论**：选 A。Arq 在 `app/workers/settings.py` 追加 12 个每 5 分钟 CronJob（`minute=0,5,...,55`，`timeout_s=900`，
`unique=True`），不加入 `functions` 列表（与 DEL-05 到期 worker 同型）。

### D5 收件人集合与降级

- **A（选）**：统一收件人解析函数（纯查询 + 单测）：
  - 待办/催办（可审批人）：LEAVE 取当前步骤 `approver_id`（active，排除提交人）；KB_DOCUMENT 取持
    `school.kb.approval` 的 active 用户（排除提交人及文档版本上传者 `kb_document_versions.created_by`，后者同样不能自批）；
    ACCOUNT_TERMINATION 取持 `school.approval.account_termination` 的 active 用户（排除提交人及关联终止申请的 `subject_user_id`）。
  - 升级：优先取租户内置角色 `school_super_admin` 的 active 用户；为空则回退持 `school.role.manage` 的 active 用户；
    仍为空回退持 `school.approval.todo` 的 active 用户；始终排除提交人与终止申请被处理人，去重。
  - 抄送：见 D2。
- B：只通知“第一个管理员”或提交人代发。单点遗漏/权限判断简单但不可靠，也不符合多人待办语义；不选。
- C：超时升级按组织树找上级负责人。当前审批单没有组织归属字段，且教师/班级范围不完整（TD-151），无法准确解析；不选。

**结论**：选 A。所有收件人来自租户内 active 用户、同一函数产出排序稳定列表（按 id），无收件人时
记录 `notified=false` 与 `skipped_reason`（`NO_ACTIVE_RECIPIENT`/`NO_ESCALATION_RECIPIENT`）。

### D6 通知触发点、模板码与失败语义

- **A（选）**：通知逻辑集中在 `app/approval/notify.py`，由审批引擎在 `submit_request()` / `decide_request()` /
  `cancel_request()` 的 `flush()` 后调用（抄送设置与超时 worker 直接调用同一模块）：
  - 提交：所有类型给可审批人 `APPROVAL_TODO`；
  - 通过/驳回：KB_DOCUMENT、LEAVE 给提交人 `APPROVAL_APPROVED`/`APPROVAL_REJECTED`；ACCOUNT_TERMINATION 跳过
    （由 termination 域既有专用模板负责，避免重复）；
  - 撤销：给可审批人 `APPROVAL_CANCELLED`；
  - 终态（通过/驳回/撤销）：给全部抄送人 `APPROVAL_CC_DECIDED`（同类型/结果文案差异）；
  - 抄送设置：仅给新增抄送人 `APPROVAL_CC_ADDED`；
  - 超时 worker：`APPROVAL_TIMEOUT_REMINDER` / `APPROVAL_TIMEOUT_ESCALATED`。
  每收件人一个 SAVEPOINT：同批复中个别收件人不存在/已停用（`MESSAGE_RECIPIENT_NOT_FOUND/UNAVAILABLE`）降级跳过并写
  `school.approval.notification_skipped` 审计，不阻断其他人；其它错误向上抛出（保持业务动作与通知同事务原子性）。
  幂等键按事件/接收者确定（`approval-todo:{request_id}:{receiver_id}`、`approval-decided:{request_id}:{submitter_id}`、
  `approval-cc-decided:{request_id}:{receiver_id}`、`approval-cancelled:{request_id}:{receiver_id}`、
  `approval-cc-added:{request_id}:{row_id}`、`approval-timeout-remind:{request_id}:{step_no}:{receiver_id}`、
  `approval-timeout-escalate:{request_id}:{step_no}:{receiver_id}`，≤128 字节），
  系统消息 helper 同租同键顺序重放返回既有消息、不重复写，重放/重试不重复发；**正文只用审批类型中文名与进度/结果，
  不含审批标题原文**（请假标题含学生姓名）、驳回理由、请假事由、删除理由等自由文本与联系方式，`ApprovalTarget` 不携带标题。
- B：把通知留给各业务域自行发。终止域重复实现、KB/LEAVE 易漏、文案与幂等口径分散；不选。
- C：通知失败全部吞掉只记日志。审批动作成功但用户无通知，且无审计，不满足“通知+审计”；不选。

**结论**：选 A。既有终止域发给被处理人的模板通知保留原样；引擎只补“可审批人待办通知”和“抄送给抄送人的通知”，
不重复发终止结果给提交人/被处理人。系统消息自身审计由消息 helper 写 `school.message.sent`（actor_realm=system）。
通知内容不含明文 PII/自由文本，审计 metadata 只放 id/类型/模板码/计数。

### D7 列表筛选与响应扩展

- **A（选）**：`list_todo`、`list_done`、新增 `list_cc` 统一支持 `type_code` 可选筛选（只接受
  `KB_DOCUMENT/LEAVE/ACCOUNT_TERMINATION`）；`list_done`、`list_cc` 再支持 `status` 可选筛选
  （`APPROVED/REJECTED/CANCELLED`；todo 固定 PENDING，传 status 也 422）；非法值 422 `APPROVAL_FILTER_INVALID`；
  cursor 继续沿用既有 `(created_at, id)` 游标与 `INVALID_CURSOR`。新增 `GET /school/approvals/cc` 路由，
  权限 `school.approval.todo`；现有 `ApprovalRequestResponse` 字段保持兼容，详情 `ApprovalDetailResponse` 增加
  `cc_recipients`，步骤视图增加 `reminded_at/escalated_at`（可为 null）。
- B：只做前端筛选、后端全量返回。数据量增长后前端过滤不现实，且 API 复用方拿不到精确结果；不选。
- C：另起 `/search` 端点。与现有 todo/done 契约分叉，前端与权限清单多一套；不选。

**结论**：选 A。分页与可见性过滤（LEAVE 仅目标审批人、TERMINATION 需权限）保持原口径，再把 `type_code/status`
条件下推到同一查询；`list_cc` 还要叠加 TERMINATION 权限条件。

### D8 迁移、RBAC 与文档

- **A（选）**：一条新迁移（down_revision `c4e6a8b0d2f1`）：
  1. 新建 `approval_cc_recipients`（约束/索引/FORCE RLS/租户策略/GRANT SELECT,INSERT,DELETE——允许整体替换删除）；
  2. `approval_types` 加两列默认值 + CHECK；`approval_steps` 加两个可空时间列 + CHECK（`escalated_at IS NULL OR
     reminded_at IS NOT NULL` 或由 worker 同步置，具体以模型/迁移一致为准）；
  3. `catalog.py` 加 `school.approval.config`、`seeds.py` 说明、迁移给存量有权限记录的 `school_super_admin` 补授一次；
  4. 同步 `docs/rbac-matrix.md`、`docs/design.md` §4.5、`docs/state-machines.md` §6 注记（超时不改状态）、
     `docs/test-plan.md`、`docs/handoff.md`、`README.md`、`docs/review-log.md`、`docs/tech-debt.md`。
- B：不新增权限码，复用 `school.role.manage` 做配置鉴权。语义错位（角色管理与审批超时配置不同），且未来要拆更麻烦；不选。

**结论**：选 A。降级删列/删表/删权限码（只删本次新增的 code 授权）；`alembic check` 无漂移，迁移回环测试覆盖约束与
RLS/权限矩阵。

## 3. 实现顺序（数据 → 服务 → 接口 → 测试）

1. **数据层**：`app/db/models/approval.py` 新增 `ApprovalCcRecipient` 模型与字段/约束；新增 Alembic 迁移
   `XXXX_m5_apv05_approval_timeouts`；`app/rbac/catalog.py` 加 `school.approval.config`；同步 `docs/rbac-matrix.md`；
   快照/权限清单测试同步。
2. **消息支撑**：`app/messaging/service.py` 加 `create_system_message_in_session()`（复用线程/投递/outbox/审计口径）；
   `app/messaging/__init__.py` 导出；补消息单元/集成用例。
3. **审批服务**：`app/approval/service.py` 增加抄送读写/列表、超时配置读写、筛选参数与详情扩展；
   `app/approval/notify.py` 增加收件人解析、模板文案与发送封装；在 `submit_request/decide_request/cancel_request` 接入；
   `app/approval/schemas`（如有）或 `app/api/school_approvals.py` 响应模型同步。
4. **超时 worker**：`app/approval/timeout.py` 实现 `process_due_approval_timeouts()` 与 Arq 入口
   `process_approval_timeouts(ctx)`；`app/workers/settings.py` 追加 12 个每 5 分钟 CronJob；`tests/test_worker_settings.py` 断言。
5. **接口**：`app/api/school_approvals.py` 增加 `GET /approvals/cc`、`PUT /approvals/{id}/cc`、
   `GET /school/approval-types`、`PUT /school/approval-types/{code}`，并给 todo/done 加查询参数；
   `docs/api` / 路由权限清单（manifest 测试）同步（若仓库有路由清单）。
6. **TDD 红→绿→重构测试清单**：
   - [ ] 单元：收件人解析/排除/回退去重、超时状态判定纯函数、幂等键长度、系统消息文案/模板码、配置校验边界。
   - [ ] 集成：真实 PG（RLS 租户/平台角色、约束）、Redis 可选；抄送 PUT/GET/detail 可见性、权限/跨租/非 PENDING；
     配置 GET/PUT/权限/审计；提交/决策/撤销/抄送/超时系统站内信与 outbox/审计/幂等不重发；worker 分页/升级/降级/
     失败隔离/无收件人不刷屏；`alembic check` 与迁移 upgrade→downgrade→upgrade 回环。
   - [ ] 业务场景：BS 审批超时/抄送完整链路（提交→24h 催办→抄送→48h 升级→审批通过→提交人/抄送人通知），
     断言数据库状态、时间戳、消息/投递/outbox、审计、业务副作用。
   - [ ] E2E：本点不做前端 UI（APV-05B 再补）；不把 E2E 当本点门禁。
   - [ ] 评估/性能：不涉及 AI；worker 批量 50/页性能只做小规模计数与无死循环测试。
7. **静态门禁**：ruff/mypy/bandit、`alembic check`、路由权限清单、RBAC 矩阵、裸 SQL 守卫（新 worker 若用裸 SQL
   需按既有豁免登记并说明）、worker settings 测试。
8. **文档与交付**：同步 `design.md`、`state-machines.md`、`test-plan.md`、`handoff.md`、`README.md`、`review-log.md`、
   `tech-debt.md`（TD-568 标已完成、TD-286 拆分余项与新增前端 TD 登记）→ 独立只读审查 → 修复复审 → commit/PR →
   PR CI 全绿 → squash 合并 → 删分支 → main push CI 确认。

## 4. 测试策略与预期断言

| 层级 | 内容 |
|---|---|
| 单元 | 收件人解析纯函数（三类类型 × 活跃/停用/提交人/被处理人/多角色去重/升级回退）；超时判定（低于阈值/仅到提醒/直接到升级/已提醒/已升级）；配置边界（1/720、escalate<=remind 拒绝）；系统消息内容与模板码、幂等键长度。 |
| 集成 | 抄送：PUT 新增/替换/清空、重复用户去重、超 20 人 422、非 PENDING 409、无权限 403、跨租 404、终止单抄送人无类型权限 422、抄送人详情可读但 decide 仍 403（若其无审批权限则 403）、拒绝审计；`GET /cc` 只返回本人被抄送且按权限过滤的单；筛选 `type_code/status` 合法/非法/分页不重不漏。配置：GET 默认值、PUT 更新与审计、非超管 403、拒绝审计、非法值 422、变更后 worker 使用新阈值。通知：提交/通过/驳回/撤销/加抄送/抄送终态/超时各模板站内信与 `message_deliveries`/outbox、审计与幂等键；同事务失败回滚；终止域专用通知不重复。Worker：24h 催办一次、48h 升级一次、直接超 48h 只升级并补记提醒、无收件人 `notified=false` 且不重复、单申请失败不影响其他、分页 >50 不重不漏、锁冲突跳过、时间戳与审计正确。 |
| 业务场景 | BS 新增 1 条（APV-05）：学生提交请假（真实 PG，消息走租户角色）→ 到 24h worker 催办审批人 → 审批人改/设抄送人 → 到 48h worker 升级超管 → 审批通过/驳回 → 学生、抄送人收到对应站内信；断言 `approval_requests/steps`、`approval_cc_recipients`、`messages`、`message_deliveries/outbox`、`audit_logs`、请假状态。 |
| E2E | 不适用（APV-05B 前端单独补）。 |
| AI 评估 | 不涉及。 |
| 性能 | 不做独立压测；断言 worker 每租户 50 条分页、无候选即停、重复运行不重复发消息/审计。 |

## 5. 预判技术债

| TD 编号 | 条目 | 处置 |
|---|---|---|
| TD-568 | 抄送/超时提醒升级/通知/筛选未建 | 本点完成后标已完成（后端 A 部分），前端仍留 APV-05B |
| TD-286 | 审批引擎最小集欠账 | 拆分：抄送/超时/通知/筛选本点完成；**附件元数据、多步审批、自批例外开关接入**留余项（新 TD 或 TD-286 保留并更新范围） |
| 新 TD-APV-05B | 审批中心前端三页签（待办/已办/抄送）+ 筛选 + 抄送人选择 + 超时/催办状态展示 + 超管超时配置界面 | 已采纳 → APV-05B（下一步或 M5 收尾） |
| 新 TD（如需） | 自定义角色默认无 `school.approval.config`，需超管显式授予；现有前端消息列表对 `sender_id=NULL` 系统消息的展示文案待 APV-05B 确认 | 已采纳 → APV-05B |
| 新 TD（如需） | 系统消息模板不进语言包/多语言，文案硬编码中文；Email 模板仍走现有纯文本/已有投递 | 已延后，复查时点：消息中心 UI/模板化需求出现时 |

## 6. 高风险确认

- 是否属于高风险功能：**是**（涉及审批权限、租户隔离、抄送可见性、租户级配置修改、超时通知与后台 worker）。
- 需要用户确认的点：
  1. D1 系统通知采用 `sender_id=NULL` 系统站内信（不借管理员账号，不让普通接口发系统消息）；
  2. D2 抄送用整体替换 PUT、仅 PENDING 可改、最多 20 人、终止单抄送人需持终止审批权限；
  3. D3 超时阈值存 `approval_types`（默认 24/48h），新增 `school.approval.config` 仅校方超管，配置修改必填理由；
  4. D4/D5 worker 每 5 分钟扫描，满 24h 催办、满 48h 升级超管；直接超 48h 只发升级并补记提醒；无收件人落时间戳防重复；
  5. D6 提交/通过/驳回/撤销/抄送/超时都写系统站内信，终止域既有专用通知不重复；正文不带理由/联系方式；
  6. 本点只做后端；前端 APV-05B、附件/多步/自批例外开关留余项（不宣称 APV-01 完整版关闭）。
- 确认结论：2026-12-21 用户通过问题卡片确认「确认，按推荐方案开始」。按 D1–D7 的 A 方案与 D8 迁移方案执行，并在
  `docs/review-log.md` 记录确认口径。

## 7. 审查对照

- 审查时重点验证：
  1. `approval_cc_recipients` RLS/租户策略/GRANT 最小权限与跨租不可见；抄送列表/详情不泄露 LEAVE/终止敏感单；
  2. `create_system_message_in_session` 只能写同租 active 收件人、幂等唯一索引生效、审计 actor_realm=system 且无 PII；
  3. 超时配置只有 `school.approval.config` 可改，权限码/种子/迁移/RBAC 矩阵一致，非法阈值被服务层与 DB CHECK 双重拒绝；
  4. worker 锁、分页、幂等时间戳：并发/重跑不重复发消息/审计，异常单隔离，无收件人不无限刷审计；
  5. 通知与业务动作同事务边界：个别不可用收件人降级不阻断，但未降级错误能回滚；终止域不出现双通知；
  6. 现有 KB/LEAVE/DEL 审批权限、自批禁令与可见性回归不变；裸 SQL 守卫与路由权限清单通过。
- 允许的偏差：前端未实现（APV-05B 范围）；附件/多步/自批例外未接（TD 余项）；文案模板细节可在实现时调整但不改模板码含义与
  幂等键规则；字段名/索引名在不改变语义前提下按模型惯例命名。

## 8. 落地注记（2026-12-21）

- 迁移 `d5f1a3c7e9b2`：`approval_cc_recipients` 含 `updated_at`；`approval_types`/`approval_steps` 四个 CHECK 使用
  `op.f("ck_<table>_<name>")` 显式全名创建/删除（避免命名约定二次加前缀导致 downgrade 找不到短名）。
- `approval_cc_recipients` 仅 `GRANT SELECT, INSERT, DELETE`（无 UPDATE）；整体替换只删除被移除项、保留未变项并新增新项。
  **独立审查 M1 修订**：`user_id`/`added_by` 外键按设计用 `ON DELETE RESTRICT`（不是 CASCADE），`request_id` 为 `CASCADE`；
  迁移回环测试断言 `confdeltype`（`c`/`r`/`r`）。
- 抄送设置服务层拒绝（404/403/409/422）与超时配置入口拒绝写独立事务审计；`PUT /cc` 对租户上下文放行以便提交人（可能无
  `school.approval.todo`）设置抄送，由服务层判定（LEAVE 必须本单指定审批人）；配置 GET 用 `_approval_config_reader`、
  PUT 用 `_approval_config_editor`，缺权限均写 `school.approval.type.denied`（action 分别 `view_config`/`update_config`）。
- **独立审查 M2 修订**：8 个通知模板正文移除 `target.title`，只用类型中文名与进度/结果；`ApprovalTarget` 删除 `title` 字段；
  测试断言通知正文不含学生姓名“张三”/事由。终止匿名化无需再清系统消息正文（消息本身不含姓名/事由）。
- **独立审查 Minor 修订**：KB 收件人解析经审批单关联文档版本排除上传者（裸 SQL 豁免补 `approval_requests`/`kb_document_versions`）；
  抄送人校验增加 `school.approval.todo`；`ApprovalCcReplacePayload.user_ids` 改为必填；集成测试补跨租 404、同租非指定教师
  403+详情 404、无 todo 抄送人 422、缺 `user_ids` 422、GET 配置拒绝审计 `view_config`，通知单测补 KB 上传者排除。
- **复审残留 Minor 修订**：`update_approval_type_config` 在更新前对 `approval_types` 目标行 `SELECT ... FOR UPDATE`，
  串行化并发配置修改并保证审计 `before/after` 链连贯；D2 候选段旧表述同步为“LEAVE 仅限本单指定审批人”。
- `create_system_message_in_session` 增加同租同幂等键顺序幂等预查；并发撞唯一索引仍报 `IntegrityError`，载荷指纹未比对，
  记 TD-580。
- 超时 worker 的 keyset SQL 拆为首页/带游标两段静态 SQL（bandit B608 清零）；分页用例与 51 条真实库分页均有断言。
- 测试证据：`tests/integration/test_approval_apv05.py` 6 例、`tests/test_approval_timeout_unit.py` 4 例、
  `tests/test_approval_notify_unit.py` 4 例、`tests/integration/test_migration_apv05_roundtrip.py` 1 例、
  `tests/business/test_bs_m5_apv05_approval_timeouts.py` 1 例（合计 16 个新测试）；关联回归与静态门禁结果见 `docs/review-log.md`。
- 新登记 TD-577（APV-05B 前端）、TD-578（自定义角色默认无配置权限）、TD-579（系统模板硬编码中文）、TD-580（系统消息幂等预查
  不校验载荷指纹/并发 IntegrityError）；TD-568 标已完成，TD-286 更新为仅余附件/多步/自批例外开关。