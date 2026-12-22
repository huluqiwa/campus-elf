# M5-DEL-SAAS 唯一超管转 SaaS 复核（TD-564）设计简报

> 对应：`docs/requirements.md` ACCOUNT-DEL-01（唯一超管由 SaaS 复核）；`docs/spec.md` §3.4.1（唯一超管申请由本校无人可批时转 SaaS 复核）；`docs/design.md` §4.5（账号删除/撤权）；`docs/milestone.md` §8 M5 退出标准；`docs/test-plan.md` BS-33；`docs/tech-debt.md` TD-564（本功能点）。
> 关联决定（用户 2026-12-22 回复「按你建议做」）：TD-286 剩余的审批附件/多步审批/`approval.self_exception_enabled` 开关接入延后；全栈真实浏览器 E2E（TD-553 等）延后；删除状态机高风险人工复审由用户确认认可；本功能点补齐唯一超管转 SaaS 复核，闭合 M5 最后一项功能缺口。

| 项 | 内容 |
|---|---|
| 日期 | 2026-12-22 |
| 状态 | 用户 2026-12-22 回复「确认」：§7 五个高风险点全部确认，可进入编码与测试 |
| 关联功能点 | TD-564：唯一超级管理员删除/撤权的平台复核流程 |
| 计划分支 | `feature/20261222-m5-del-saas` |
| 验收引用 | `docs/spec.md` §3.4.1、`docs/design.md` §4.5、`docs/milestone.md` §8 M5、`docs/test-plan.md` BS-33、TD-564 |

## 1. 目标与验收

### 1.1 目标

1. **放开唯一超管提交，不再一律 409 拦截**：当前本人自助申请与管理员撤权/删除唯一活跃超管都会返回 409 `ACCOUNT_TERMINATION_SAAS_REVIEW_REQUIRED`。本点改为：
   - 目标用户是本校唯一活跃 `school_super_admin` 时，提交成功创建申请单，状态为 `PENDING_SAAS_REVIEW`（「等待平台复核」），**不创建本校审批单**（审批中心看不到、本校任何人不能审批）；
   - 管理员入口提交时同事务通知被处理人「已提交平台复核」；本人自助提交不额外通知；
   - 非唯一超管（普通用户、多名超管中的一名）保持现有本校审批流程不变，仍进入 `PENDING_APPROVAL` 并创建 `ACCOUNT_TERMINATION` 审批单；
   - 同一用户已有进行中申请（含 `PENDING_SAAS_REVIEW`）仍拒绝重复提交；提交幂等重放/同键异载荷规则不变。
2. **平台侧复核队列与决定接口（realm=platform）**：
   - 新增平台 realm 接口（按租户访问，避免跨租全表扫描）：
     - `GET /api/v1/platform/tenants/{tenant_id}/account-terminations?status=&limit=&cursor=`：列表，默认返回该租户全部状态的终止申请（可按状态/发起方式筛选，按 `(created_at, id)` 倒序游标分页，`limit 1–50` 默认 20）；`items` 含申请 id、状态、发起方式、被处理人 id/显示名/类型、发起人 id/显示名、申请理由、创建时间、保留期截止时间、平台复核时间/结果；不返回登录名、邮箱、学号/工号、手机号、删除证明对象键、范围哈希、删除范围 JSON；
     - `GET /api/v1/platform/tenants/{tenant_id}/account-terminations/{termination_id}`：详情，含列表字段 + 事件时间线 + 平台复核人/时间/理由；跨租/不存在统一 404；
     - `POST /api/v1/platform/tenants/{tenant_id}/account-terminations/{termination_id}/review`：请求体 `{decision: "approve" | "reject", reason: string}`，必填 `Idempotency-Key` 请求头；返回 `{id, status, decision, replayed, saas_reviewed_at}`；
   - 平台复核人通过后，申请直接进入与本校审批通过完全一致的 `RETENTION_READONLY`（5 天保留期）：用户 `status='retention_readonly'`、`token_version+1`、撤销未撤销未过期刷新令牌家族（`revoked_reason='account_deleted'`）、写事件、平台通道站内信 + 有邮箱时邮件 outbox、平台审计；提交后 best-effort 清 Redis 会话；
   - 平台复核人驳回后，申请进入 `REJECTED`，用户状态不变（仍 active），写事件、平台通道站内信、平台审计；理由必填；
   - 平台复核通过/驳回均要求理由 1–500 字（平台高风险管理动作留痕；与本校审批「仅驳回必填」略有差异）；
   - 平台复核人只有 `platform.account_termination.review` 权限才能访问上述三个接口；默认仅 `platform_super_admin` 持有；租户账号/平台运营/平台审计无权限（403 并写现有权限拒绝审计）。
3. **幂等与并发**：
   - 同一平台复核人 + 同一 `Idempotency-Key` + 同一申请 + 同 `decision/reason` 重放返回 200 `replayed=true`，不重复产生事件/通知/审计/状态变更；
   - 同键但申请 id、决定或理由不同返回 409 `IDEMPOTENCY_KEY_REUSED`；
   - 同一申请被并发通过/驳回（不同键或不同复核人）只允许一个成功，另一个 409；申请已不在 `PENDING_SAAS_REVIEW` 时不允许再次决定（幂等重放除外）。
4. **租户侧查询与页面状态适配**：
   - B 端列表筛选支持 `PENDING_SAAS_REVIEW`；详情/列表显示「等待平台复核」；页面提示「等待平台复核，本校不提供通过/驳回」；`approval_request_id` 为 null；无权限/跨租行为不变；
   - C 端 `/me` 返回 `PENDING_SAAS_REVIEW` 状态与事件，页面显示「等待平台复核」与结果说明（平台驳回理由复用 `reject_reason` 展示）；进行中判断包含该状态，期间不允许重复提交；
   - 管理端/C 端状态与事件文案补齐：`PENDING_SAAS_REVIEW` =「等待平台复核」/「等待平台复核」；事件 `saas_approved` =「平台复核通过」；`saas_rejected` =「平台复核驳回」；时间线平台事件操作人为空时显示「平台复核」。
5. **文档与 M5 收口**：同步 `docs/design.md` §4.5 落地注记、`docs/state-machines.md` §8、`docs/rbac-matrix.md`（新增权限码与平台角色默认列）、`docs/test-plan.md` BS-33 证据、`docs/tech-debt.md`（TD-564 完成；TD-286/TD-553 明确延后处置与复查时点）、`docs/milestone.md` §8 M5 收尾评审记录（含删除状态机人工复审确认、TD-286 其余项与全栈 E2E 延后决定）、`docs/handoff.md`、`README.md`、`docs/review-log.md` 与设计简报实现结果。

### 1.2 对照验收

- **BS-33 唯一超管删除（主场景）**：Given 学校只有一名 active `school_super_admin`，When 该超管本人提交删除（或另一持 `school.account_termination.request` 的管理员提交撤权），Then 返回 201 且 `status=PENDING_SAAS_REVIEW`、无本校审批单、审批中心待办不出现；平台超管在平台队列可见该申请；平台超管通过后申请进入 `RETENTION_READONLY`（5 天）、用户变只读、旧会话失效、重新登录只读、写接口 403、平台通道通知与审计留痕；到期 worker 仍可按既有链路生成删除证明并匿名化。
- **平台驳回**：When 平台超管填理由驳回，Then 申请 `REJECTED`、用户保持 active、C 端进度可见驳回理由、通知与审计落库；可重新提交。
- **不能本校自批**：When 租户侧任何角色（包括超管本人或其他管理员）尝试通过审批中心或既有终止审批接口处理该申请，Then 无对应审批单/接口 404 或 403，绝不改变状态；平台接口拒绝租户 token 与无权限平台角色。
- **权限与跨租隔离**：When 无 `platform.account_termination.review` 的平台账号访问平台接口，Then 403 并写权限拒绝审计；When 用 A 租户 id 访问 B 租户申请，Then 404 且无数据泄漏；平台列表/详情不返回登录名、邮箱、学号/工号、删除证明对象键/范围哈希。
- **幂等与并发**：同键同载荷重放 200 不重复副作用；同键异载荷 409；并发 approve/reject 恰一成功另一 409；已决定后换键再决定 409。
- **非唯一超管回归**：普通用户/多超管场景仍走 `PENDING_APPROVAL` 与本校审批中心，既有 23 例账号删除集成/业务测试与前端 mock E2E 全过。
- **前端状态**：B/C 端遇到 `PENDING_SAAS_REVIEW` 显示正确中文状态、无障碍提示与操作门禁（不出现本校通过/驳回/申诉/冻结按钮）；平台事件有中文标签；未知状态仍按原 fail-safe 显示。
- **迁移门禁**：新增迁移可 upgrade → downgrade → upgrade 往返；存在 `PENDING_SAAS_REVIEW` 或已平台复核数据时 downgrade 显式报错阻断（有专门迁移测试验证）；FORCE RLS/GRANT/CHECK/全局部分唯一索引/新权限与内置平台角色补授均被迁移测试与 `alembic check` 覆盖；不破坏既有数据。

### 1.3 明确不做（本点边界）

- 不新建平台前端应用/页面（仓库当前只有管理端 `apps/admin` 与 C 端 `apps/campus`，平台侧既有租户审核等也只有后端接口）；平台复核先以平台 realm API 提供，运营可通过现有平台账号调用。
- 不做跨租全局复核队列（必须选定 `tenant_id`，租户列表复用既有 `GET /platform/tenants`）。
- 不做平台侧站内信/邮件催办、不向平台复核人发通知（无平台消息中心收件箱）；平台复核人通过队列接口查询待办。
- 不改变本校审批流程、不新增租户侧审批入口；不让平台复核人进入审批中心或使用租户审批接口。
- 不做删除证明下载/证据详情扩展；不修改到期匿名化 worker（其只扫描 `RETENTION_READONLY`，平台通过后自然接入）。
- 不实现 TD-286 剩余项（审批附件、多步审批、自批例外开关）、不补全栈真实浏览器 E2E（TD-553 等），按用户 2026-12-22 决定延后并写入 M5 收尾记录。
- 不做审批复核撤回/二次改判（平台决定即终局；如需撤销只能走账号恢复的独立流程，当前无此接口）。

## 2. 候选方案与选择

### D1 状态与数据承载：在原终止申请表扩展（选 A）

- **A（选）**：`account_termination_requests` 新增状态 `PENDING_SAAS_REVIEW`，并在同一行新增平台复核列：`saas_reviewed_by`（`platform_users.id`，FK RESTRICT）、`saas_reviewed_at`、`saas_review_reason`、`saas_review_idempotency_key`、`saas_review_hash`。平台复核不创建 `approval_requests` 行（`account_termination_request_id` 为空时不关联，`approval_request_id` 返回 null）。
  - 优点：单一状态机主单，行锁 + 状态 CHECK + 部分唯一索引即可保证并发唯一；无需同步两张表的生命周期；到期 worker、申诉/冻结、列表/详情均可复用；平台通过后与本校通过落在同一组字段/副作用上。
  - 缺点：主表多 5 个可空列与一段更复杂的 CHECK；迁移 downgrade 需先清理平台复核数据；需要调整 `approved_by` 与 `saas_reviewed_by` 二选一的约束。
- **B 独立 `saas_termination_reviews` 表**：终止申请仍为 `PENDING_APPROVAL` 或 `REQUESTED`，另建平台复核任务表驱动状态。
  - 优点：主表字段不动。
  - 缺点：两个状态机需要事务内同步，容易出现「申请等审批但无人可批」或「复核已决定但申请未流转」的死单/漂移；列表/详情/到期 worker 都要识别两套来源；幂等与并发要跨表锁，复杂度显著更高。
- **C 复用审批引擎 + 平台系统账号**：为平台复核在租户内造一个系统审批人或把审批引擎跨 realm 扩展。
  - 优点：审批界面/表结构看似复用。
  - 缺点：跨 realm 身份与租户边界红线冲突（租户审批人 FK 指向同租 `users`，平台用户不在租户内）；系统账号可批会污染审计与自批语义，数据库/权限边界难以证明，不可选。

### D2 平台接口边界：租户子资源（选 A）

- **A（选）**：`GET/POST /platform/tenants/{tenant_id}/account-terminations...`，与既有 `GET /platform/tenants/{tenant_id}/review-records` 同构。
  - 优点：平台先通过既有 `GET /platform/tenants` 选学校；每个请求只进入一个租户上下文，`tenant_id` 显式且可审计，不依赖给 `campus_elf_platform` 开放租户业务表跨租读权限；游标分页仍是单租户索引查询，简单可靠。
  - 缺点：运营不能在一个列表里看全国待复核；需要先选学校（当前平台运营规模可接受）。
- **B 全局平台队列**：`GET /platform/account-terminations` 跨租扫描全部学校。
  - 优点：运营一个页面看全量。
  - 缺点：需新增跨租查询通道/RLS 例外/跨租 keyset 游标或先给平台角色授业务表读权限，扩大租户隔离面；与现有平台接口「一次只允许一个 tenant_id」的 TD-153 约束冲突；本点无平台前端，收益低、风险高。
- **C 租户接口加 `saas_review` 参数或另开 `/school/.../saas-review`**：不选，仍属租户 realm，无法证明平台身份，违背跨 realm 权限边界。

### D3 权限与默认授予（选 A）

- **A（选）**：权限目录新增 `platform.account_termination.review`（module=platform）；默认仅 `platform_super_admin` 持有（平台超管按目录全量自动包含）；平台运营、平台审计默认不授予；迁移 `sync_rbac_definitions_sync` + 对内置 `platform_super_admin` 幂等补授 `ON CONFLICT DO NOTHING`（不依赖其是否仍持其它权限记录；平台超管是目录全量角色，与租户端 TD-150「已被运营清空不复活」语义不同）。
- **B 拆成 `platform.account_termination.view` + `.review`**：把 view 给运营/审计、review 给超管。
  - 优点：职责分离更细。
  - 缺点：新增 2 个权限码、矩阵/路由守卫/测试面更大；本点无平台前端，运营/审计暂无只读队列消费场景；先最小权限（仅超管）更安全，后续有需求再拆只读码。
- **C 复用 `platform.tenant.review` 或 `platform.audit.view`**：
  - 优点：不加码。
  - 缺点：学校开通审核权限被扩大到可删除学校超管账号，权限语义混用、最小权限被破坏；审计只读也不能等同于可做删除决定。不可选。

### D4 平台决定语义与副作用（选 A）

- **A（选）**：平台决定支持 `approve` / `reject`，两者均要求理由 1–500 字。
  - `approve`：锁申请行（`FOR UPDATE`）→ 校验 `status=PENDING_SAAS_REVIEW` → 锁用户行复核 `status='active'` → 申请转 `RETENTION_READONLY`、`approved_by=NULL`、`saas_reviewed_by/at/reason` 落库、`retention_start_at=now`、`retention_end_at=now+5 天`、事件 `saas_approved`（actor null，reason）→ 用户 `retention_readonly` + `token_version+1` + 撤销活跃刷新家族 → 平台通道通知/邮件 outbox → 平台审计 `platform.account_termination.approved`（`actor_realm='platform'`、`actor_id=平台账号`、`tenant_id=目标租户`）；提交后清 Redis 会话。
  - `reject`：锁申请行 → 校验状态 → 申请转 `REJECTED`、`saas_reviewed_by/at/reason` 落库、事件 `saas_rejected`（actor null，reason）→ 平台通道通知/邮件 outbox → 平台审计 `platform.account_termination.rejected`；用户状态不变。
  - 复核通过不再重新校验「是否仍为唯一超管」（只校验目标仍 active）：提交时已确认资格，平台复核本身比本校审批更严格；若等待期间新增了第二超管，仍由平台完成更严格复核，避免流程因组织变化悬空。若目标已非 active 则 409 `ACCOUNT_TERMINATION_SUBJECT_UNAVAILABLE`（与本校通过同口径），不产生半成品。
- **B 平台只登记复核意见，由租户系统再执行**：平台通过后仍停在待处理等本校/系统消费。
  - 缺点：增加第二段消费者和失败重试，用户状态不立即确定；本校无人可批问题仍可能死单；不选。
- **C 平台只允许驳回，不允许通过**：最保守但无法解决「唯一超管真实需要删除/离职」的业务需求，BS-33「转 SaaS 复核」未闭环；不选。

### D5 通知通道（选 A）

- **A（选）**：在 `app/messaging/service.py` 增加内部函数 `create_platform_message_in_session`：在终止决定同一租户事务内创建 `PLATFORM` 通道线程/消息（`sender_platform_id=平台复核人`、`sender_id=NULL`、`channel=PLATFORM`、`template_code=ACCOUNT_TERMINATION_APPROVED/REJECTED`）、写邮件 outbox（有邮箱时）、写 `platform.message.sent` 审计；仅对终止模板显式允许 `retention_readonly` 收件人（与既有 `_notify_subject` 口径一致，普通平台发送接口仍只允许 active，不扩大 TD-569 的缺口）。
  - 优点：通知真实归属平台复核人，C 端消息中心能区分平台消息；与主事务原子；复用 email outbox 重试/死信机制。
  - 缺点：消息服务新增一个跨域内部函数与相应单测/集成测试；平台发送者不能撤回通知。
- **B 用系统消息（`sender_id=NULL, sender_platform_id=NULL`）**：实现更少，但无法区分「系统自动」与「平台复核」，审计也丢失平台操作人；不选。
- **C 借用被处理人/某个租户管理员做发送者**：会出现「自己给自己发」或身份误归因，且被处理人进入只读后发送者不可用；不选。

### D6 幂等与并发（选 A）

- **A（选）**：复核列直接放主表：`saas_reviewed_by`、`saas_reviewed_at`、`saas_review_reason`、`saas_review_idempotency_key`、`saas_review_hash`；部分唯一索引 `(saas_reviewed_by, saas_review_idempotency_key) WHERE saas_review_idempotency_key IS NOT NULL`；请求指纹 = `sha256("saas-review|tenant_id|request_id|platform_user_id|decision|reason")`。
  - 重放：先锁申请行；若状态已非 `PENDING_SAAS_REVIEW`，查同复核人同键记录，若请求指纹一致返回 `replayed=true`；不一致返回 409 `IDEMPOTENCY_KEY_REUSED`；无匹配则 409 `ACCOUNT_TERMINATION_NOT_PENDING`。
  - 并发：行锁串行化；唯一索引兜底同键并发；不同键并发时后到者看到状态已变返回 409。
- **B 新建独立复核决定表**：记录更多历史（理论上可多次复核），但当前只允许一次终局决定，主表列 + 唯一索引已足够；独立表增加 join 与迁移；不选。
- 说明：平台复核人 id 使用 `platform_users.id`；`saas_reviewed_by` 与 `approved_by` 在同一申请上互斥（本校审批置 `approved_by`、平台复核置 `saas_reviewed_by`，另一列为空）。

### D7 事件与审计口径（选 A）

- **A（选）**：
  - 事件类型新增 `saas_approved` / `saas_rejected`；`actor_id` 均为 NULL（与 `anonymized` 同列）；CHECK 改为 `event_type IN ('anonymized','saas_approved','saas_rejected') AND actor_id IS NULL OR event_type NOT IN (...) AND actor_id IS NOT NULL`；
  - C 端 `reject_reason` 取最后一个 `rejected` 或 `saas_rejected` 事件理由；B 端详情时间线原样返回事件类型/时间/操作人 null/理由；租户 UI 不展示平台复核人身份，只展示「平台复核」标签与理由；
  - 平台审计：`platform.account_termination.approved/rejected`（`actor_realm='platform'`、`actor_id=平台账号`、`tenant_id=目标租户`、metadata 含 `request_id/subject_user_id/initiator_type/decision/to_status/retention_end_at/notified/message_id` 等不含 PII 的字段）；复核拒绝/非法状态/跨租 404 等写 `platform.account_termination.review.denied`（tenant_id 仅在可解析时写）。
  - 平台列表/详情读取成功是否写审计？参考既有「只读成功不写审计」，平台高敏读取也可考虑强制审计；但本点先与平台现有只读接口一致不逐次写成功审计（除非用户确认要求），平台审计日志已记录复核决定；跨租/无权限仍由权限/拒绝路径审计。
- **B 复用 `approved/rejected` 事件并让 actor 指向请求人**：会伪造操作人且违反现有事件 CHECK；不选。
- 需要同步 `docs/design.md` §4.5 / `state-machines.md` §8 的事件枚举说明。

### D8 前端范围（选 A）

- **A（选）**：仓库无平台前端（`frontend/apps` 只有 admin/campus），本点只提供平台 realm API；更新管理端 `termination-logic.ts` / 页面与 C 端 `termination-logic.ts` / 页面：状态标签、筛选选项、事件标签、`awaitingApprovalHint`、`campusTerminationOutcomeText`、进行中状态集合、操作门禁（`PENDING_SAAS_REVIEW` 下本校不显示通过/驳回/申诉/冻结/解冻）；补纯逻辑单测与 mock E2E 断言（不新增真实浏览器全栈链）。
- **B 新建平台前端 app**：超出本点范围、项目当前无平台 UI 脚手架/登录/路由；不选，登记为后续体验项（见 §6）。

### D9 迁移与兼容（选 A）

- **A（选）**：新增一个迁移（接在当前 head 后）：
  - `account_termination_requests.status` CHECK 扩为含 `PENDING_SAAS_REVIEW`；重建 `retention_fields_consistent` CHECK：
    - `PENDING_APPROVAL` / `PENDING_SAAS_REVIEW`：`approved_by`、`saas_reviewed_by/at/reason/key/hash`、`retention_start_at/end_at`、冻结/申诉字段均空；
    - `RETENTION_READONLY` / `APPEALED` / `FROZEN`：`retention_start/end` 齐全且 `end > start`，且 `approved_by` 与 `saas_reviewed_by` **二选一非空**；`saas_reviewed_at/reason` 与 `saas_reviewed_by` 同步非空（本校审批时平台三列空；平台审批时 `approved_by` 空、平台三列非空）；
    - `REJECTED`：允许本校驳回（`approved_by/saas_*` 均空）或平台驳回（`saas_reviewed_by/at/reason` 非空、`approved_by` 空）；其余终态保持既有约束；
  - `ACTIVE` 部分唯一索引 `uq_account_termination_requests_tenant_subject_active` 的 WHERE 加入 `PENDING_SAAS_REVIEW`（迁移 drop/recreate index）；
  - 新列长度 CHECK：`saas_review_reason IS NULL OR char_length(saas_review_reason) <= 500`；`saas_review_idempotency_key` 8–128（写接口另校验）；`saas_review_hash` 64 位；
  - 部分唯一索引 `uq_account_termination_requests_saas_reviewer_key (saas_reviewed_by, saas_review_idempotency_key) WHERE saas_review_idempotency_key IS NOT NULL`；
  - `saas_reviewed_by` FK `platform_users.id` ON DELETE RESTRICT（跨表引用沿用 `messages.sender_platform_id` 先例）；
  - 事件表 CHECK `event_type_valid` 扩 `saas_approved/saas_rejected`；`event_actor_semantics` 按 D7 重建；
  - 同步权限目录：`sync_rbac_definitions_sync` + 存量 `platform_super_admin` 角色补授新权限；
  - 更新模型、迁移往返/RLS/GRANT 测试（租户表仍仅 `campus_elf_tenant` 有策略和 DML，平台表权限不扩散）。
  - downgrade 前提：若存在 `PENDING_SAAS_REVIEW` 或已平台复核的数据，迁移以 DO 块显式 `raise exception` 阻断（先归档清理再降级）；迁移测试覆盖「插入 `PENDING_SAAS_REVIEW` 后 downgrade 被阻断且列仍在」与可回滚数据往返。
- **B 只加新表不改主表 CHECK**：被 D1 否决。

## 3. 选择结论

- 采用 **D1-A + D2-A + D3-A + D4-A + D5-A + D6-A + D7-A + D8-A + D9-A**。
- 理由：在保持「一张终止申请单、一条 5 天保留期状态机」的前提下闭合「转 SaaS 复核」；平台边界只开单租户子资源、只给平台超管一个权限码；平台通过后复用既有到期匿名化/申诉/冻结/删除证明链路，不引入第二套状态机或跨 realm 系统账号。
- 对 spec/design 的影响：`docs/spec.md` 仅写「唯一超管由 SaaS 复核」，本设计把细节落到 `docs/design.md` §4.5、`docs/state-machines.md` §8、`docs/rbac-matrix.md` 与 `docs/milestone.md` §8；不需要修改需求/spec 的范围（原需求即要求转 SaaS 复核），仅回写落地注记。
- 对既有实现的影响：移除提交时 409 拦截逻辑与旧错误码断言；旧错误码 `ACCOUNT_TERMINATION_SAAS_REVIEW_REQUIRED` 不再返回（文档与测试同步移除）；本校审批/申诉/冻结/到期匿名化接口契约不变；既有本地审批 `approved_by` 语义不变。

## 4. 实现顺序（数据 → 接口 → 界面）

1. **数据层 + 迁移**：更新 `app/db/models/termination.py` 状态/事件/列/CHECK/索引与 `app/rbac/catalog.py`、`seeds.py`、`rbac-matrix.md` 的权限目录；写新 Alembic 迁移与往返/约束/权限测试。
2. **服务层（TDD 红→绿）**：
   - 提交路径：`_create_request_in_session` 对唯一活跃超管创建 `PENDING_SAAS_REVIEW`（不调 `submit_request`）、通知文案调整、响应 `approval_request_id=None`、审计 metadata 区分 `routed_to=saas`；
   - 平台服务：新增 `app/termination/saas_review.py`（或 service 内分区）实现租户校验、列表/详情/决定、幂等重放、行锁、通过/驳回副作用；复用终止服务公共逻辑时避免把平台身份写入租户审批字段；
   - 通知：`messaging/service.py` 增加 `create_platform_message_in_session`，接入终止模板与 outbox；补消息域单测/集成测试（普通平台发送仍只允许 active）；
   - C 端 `reject_reason` 查询兼容 `saas_rejected`；
   - 平台 API：新增 `app/api/platform_account_terminations.py`（前缀 `/platform/tenants/{tenant_id}/account-terminations`，`require_permission("platform.account_termination.review", realm="platform")`），注册到 `main.py`，补路由权限清单/拒绝审计。
3. **前端适配**：`frontend/packages/api-client` 类型补新状态/事件；admin `termination-logic.ts`/`AccountTerminationsView.vue`/详情抽屉；campus `termination-logic.ts`/`AccountTerminationView.vue`；补单测与 mock E2E（状态筛选、提示、门禁、平台事件标签）。
4. **测试与门禁**：单测/集成/业务场景 BS-33/迁移往返/路由权限清单/RLS-GRANT/既有终止与审批回归；`ruff`、`mypy`、`bandit`、`alembic check`、前端 `typecheck`/单测/变更 eslint/prettier/mock E2E；独立审查（0 Blocker/0 Major）后再提交 PR。
5. **文档回写**：设计简报结果节、design/state-machines/rbac-matrix/test-plan BS-33/tech-debt TD-564、TD-286/TD-553 延后处置、milestone §8 M5 收尾评审、handoff、README、review-log；PR CI 与 main push CI 全绿后合并，删分支。

## 5. 测试策略

- **单元测试**：平台复核请求指纹/幂等匹配；状态/事件常量与前端纯逻辑（状态→标签、门禁、拒绝理由展示、平台事件标签）；`create_platform_message_in_session` 参数与模板/收件人边界；权限目录与矩阵一致性守卫。
- **集成测试（真实 PG/Redis/MinIO，LLM 无关）**：
  - 唯一超管自助/管理员撤权提交 → 201 `PENDING_SAAS_REVIEW`、无审批单、通知与拒绝/成功审计；重复申请/幂等重放；非唯一超管仍 `PENDING_APPROVAL`；
  - 平台接口权限矩阵：平台超管 200/201，平台运营/审计 403，租户超管 403，未知租户/跨租 404；列表/详情最小字段、筛选/分页/非法参数 422；
  - 平台通过：状态/字段/用户只读/刷新撤销/旧 access 401/重新登录只读/写 403/平台通道站内信+outbox/事件/平台审计；`approved_by` 为空、`saas_reviewed_by` 正确；
  - 平台驳回：必填理由 422 + 拒绝审计、`REJECTED`、用户 active、通知/事件/审计；驳回后可重新提交；
  - 幂等重放 200 无新增副作用、同键异载荷 409；并发双决定恰一成功；终态后再决定 409；
  - 迁移往返、RLS/GRANT、CHECK（平台/本校审批二选一、`PENDING_SAAS_REVIEW` 字段约束）、部分唯一索引、权限补授；
  - 既有 `test_account_termination.py`（改为断言新流程后保留其余用例）、`test_account_termination_ui_api.py`、`test_account_termination_expiry.py`、消息/平台消息与审批回归。
- **业务场景测试**：BS-33 两条完整链路：
  1. 唯一超管本人提交 → 平台队列可见 → 平台通过（理由）→ 用户只读/旧会话失效/写 403 → C 端可见状态与平台事件 → 管理员冻结/解冻或到期 worker 匿名化证明 → 审计链对账；
  2. 管理员对唯一超管发起撤权 → 平台驳回（理由）→ 用户仍 active/可登录 → C 端可见 `reject_reason` → 重新提交成功；另一条验证本校审批中心无待办、tenant 调用平台接口 403。
- **前端测试**：纯逻辑单测（新增状态/事件/门禁/原因）；管理端与 C 端 mock E2E 覆盖新状态展示、筛选、无本校审批入口、平台驳回原因展示；既有 42 条 mock E2E 回归。
- **静态与迁移门禁**：`ruff`、`mypy`、`bandit`、`alembic check`、迁移 downgrade↔upgrade 往返、`git diff --check`。
- **E2E/性能/评估**：不新增真实浏览器全栈 E2E（按用户决定延后，TD-553 类）；性能沿用单租户列表游标分页与行锁，不新增批量/重任务；无 AI 评估变更。

## 6. 预判技术债（本次已知取舍，登记 `docs/tech-debt.md`）

1. **无平台前端与全局待办队列（TD-590）**：平台复核只有 API 且必须按 `tenant_id` 查询；运营需要先选学校、无统一待办列表/通知。影响：运营发现待复核单效率低，但安全边界最小；建议在出现真实运营需求时补平台管理与全局队列（新增只读跨租视图需单独设计 RLS/审计）；去向：M6 或平台运营前台批次。
2. **平台只读查询不逐次写成功审计（TD-591）**：列表/详情成功访问不写审计，仅决定/拒绝/权限拒绝入审计；影响：平台查看过哪些敏感申请无法从审计逐次回溯；建议后续在平台侧评估强制读审计（与跨租只读通道同口径）；去向：M6 平台审计增强。
3. **平台复核人通知缺失（TD-592）**：无平台站内信/邮件提醒，需人工查队列；影响：待复核单可能停留较久；建议在平台消息中心/工单出现后补通知；去向：后续平台运营批次。
4. **平台通过不重查唯一超管身份**：只校验目标 active；若等待期间租户新增第二超管，仍由平台完成更严格复核；影响：可能出现「本可本校审批但仍走平台」的流程记录，不越权、不阻断；建议保留该语义并在设计文档说明，若运营要求重路由再改；去向：观察项/不单列 TD 或并入说明。
5. **通知复用平台通道且不可回复**：被处理人只能查看，不能回复平台通知；影响：申诉仍走既有申诉入口，不阻断；建议保持；去向：无。
6. **旧错误码移除的兼容性（TD-593）**：`ACCOUNT_TERMINATION_SAAS_REVIEW_REQUIRED` 不再返回，旧客户端若按此码分支需更新；影响：仅仓库内前端/测试，仓库外无正式调用方；建议在 changelog/README 说明；去向：本点文档注记。
7. **消息构造函数重复（TD-594）**：新增 `create_platform_message_in_session` 与既有 `send_platform_message` 有重复逻辑；影响：两处平台消息审计/降级口径可能漂移；建议后续合并为单一内部构造器并保留两入口薄封装；去向：M6 消息服务整理（复查时点：下次改动平台消息时或 M6 初）。

## 7. 高风险确认（需用户确认后编码）

1. **新增权限码与边界**：新增 `platform.account_termination.review`，默认只给内置平台超管 `platform_super_admin`（平台运营/审计看不到、不能批）。
2. **状态机与迁移**：在原终止申请表加 `PENDING_SAAS_REVIEW` 与平台复核列；平台通过后与本校通过同样直接进入 5 天只读保留期（用户立刻失去写权限并强制重登）；平台驳回用户保持 active；本校侧不产生审批单、审批中心不可见。
3. **平台决定必须填理由**：通过和驳回都必填 1–500 字，且必须带 `Idempotency-Key`；平台决定为终局，不提供撤回/改判。
4. **通知与审计**：平台决定用 PLATFORM 通道站内信 + 邮件 outbox 通知被处理人，平台审计 `actor_realm=platform` 且带目标 `tenant_id`；C 端展示平台驳回理由但不展示平台复核人身份。
5. **平台入口暂不做前端**：本点仅后端平台 API + 管理端/C 端状态适配；平台复核通过现有平台账号调用接口完成，平台管理与全局队列登记技术债。

## 8. 实现结果

**实现与迁移**：新增迁移 `e7b2c4d6f8a0_m5_del_saas_review.py`（down `d5f1a3c7e9b2`）：`account_termination_requests.status` 加 `PENDING_SAAS_REVIEW`，新增平台复核六列 `saas_reviewed_by/saas_reviewed_at/saas_review_decision/saas_review_reason/saas_review_idempotency_key/saas_review_hash`、一致性 CHECK、平台/本校来源互斥 CHECK、平台用户 FK、平台幂等部分唯一索引 `(saas_reviewed_by, saas_review_idempotency_key) WHERE saas_reviewed_by IS NOT NULL AND saas_review_idempotency_key IS NOT NULL`（不含 `tenant_id`，同复核人跨租复用同键也会被拒绝）；`account_termination_events.event_type` 加 `saas_approved/saas_rejected` 并更新 actor 语义 CHECK；权限目录新增 `platform.account_termination.review`，迁移按目录对内置 `platform_super_admin` 幂等补授 `ON CONFLICT DO NOTHING`（不依赖存量是否仍持其它权限记录）；downgrade 遇到 `PENDING_SAAS_REVIEW` 或平台复核字段非空时显式报错阻断，否则先清掉该权限的全部平台角色授权（含手工授给其它角色）再删除权限。**实现差异补充**：为显式区分平台 approve/reject，新增 `saas_review_decision` 列（六列之一），不改变 D2-A 语义。

**接口**：`backend/app/api/platform_account_terminations.py`（前缀 `/api/v1/platform/tenants/{tenant_id}/account-terminations`）：`GET` 列表（`status` 默认不筛选即返回全部，可按 10 档状态与 `initiator_type` 筛选、`limit` 1–50 默认 20 由服务校验、游标 `(created_at,id)` 倒序；最小字段不含 login_id/email/证明对象键）、`GET /{termination_id}` 详情、`POST /{termination_id}/review`（`decision: approve|reject`、`reason` 1–500 字、必填 `Idempotency-Key`；200 含 `replayed`）。业务拒绝（404/409/422）写 `platform.account_termination.review.denied` 审计（写审计前在平台库校验目标租户存在：存在时审计列 `tenant_id` 写目标租户，未知租户即使先因参数非法被拒也写 NULL；metadata 含 `target_tenant_id`、`decision`（截断 32 字或 null）、`action`、`code`）；入口权限 403 由 `require_permission` 写既有 `auth.permission.denied`；路径 UUID/非整数查询参数的 FastAPI 框架 422 按既有惯例不写自定义拒绝审计（`limit` 范围由服务校验并写拒绝审计）。

**服务**：`backend/app/termination/saas_review.py`（`list_platform_terminations`/`get_platform_termination_detail`/`review_platform_termination`/`record_platform_review_denied` 与视图），通过/驳回均在同一事务完成状态与六列写入、事件（`actor_id=NULL`）、PLATFORM 通道站内信 + 邮件 outbox（复用 `messaging.service.create_platform_message_in_session`）、平台审计（`platform.account_termination.approved/rejected`，`actor_realm=platform`，`tenant_id=目标租户`，metadata 带 `decision/reason` 截断）；通过同时撤 active refresh 家族 + 用户 `retention_readonly` + `token_version+1` + 提交后 best-effort 清 Redis 会话；终局后再次 review 409 `ACCOUNT_TERMINATION_NOT_PENDING`；幂等唯一索引全局（不含 `tenant_id`），同复核人跨租复用同键触发唯一冲突并返回 409 `IDEMPOTENCY_KEY_REUSED`（不改目标申请）；`_decision_view` 对数据缺失直接抛 `RuntimeError`，不伪造空决定/当前时间。`backend/app/termination/service.py` 提交路径按「目标是否唯一活跃超管」分流：唯一超管写 `PENDING_SAAS_REVIEW`、不生成 `approval_requests`、管理员通知文案「已提交平台复核」、审计 `routed_to="saas_review"`；C 端 `reject_reason` 兼容 `rejected/saas_rejected`。重复的平台消息构造代码登记 TD-594。

**前端**：`packages/api-client/src/account-termination.ts` 增 `PENDING_SAAS_REVIEW`；管理端 `termination-logic.ts` 增状态元/事件标签/`terminationEventActorLabel`/平台复核提示并移除旧错误码文案，`TerminationDetailDrawer.vue` 平台事件空操作人显示「平台复核」；C 端 `termination-logic.ts` 增 `PENDING_SAAS_REVIEW` 为进行中、状态元、事件标签与结果文案「等待平台复核，平台通过后将进入 5 天只读保留期」；`AccountTerminationsView.vue` 状态筛选由元数据自动包含新状态。

**验证（2026-12-22 本地）**：`tests/integration/test_account_termination_saas_review.py` 7 passed；`tests/integration/test_migration_del_saas_roundtrip.py` 2 passed；`tests/business/test_bs_m5_del_saas.py` 2 passed；`tests/test_saas_review_unit.py` 2 passed；回归（`test_account_termination.py`、`test_account_termination_ui_api.py`、`test_message_center.py`、`test_rls_policy_coverage.py`、`test_rbac_matrix_unit.py`、`test_account_termination_expiry.py`、`test_bs_m5_del_termination.py`、`test_migration_del05_roundtrip.py` 等）通过；`ruff check app tests scripts alembic`、`mypy --no-incremental app tests`、`mypy --no-incremental --explicit-package-bases scripts`、bandit（app/alembic）、`alembic -x db_url=... upgrade head && check` 通过。前端 `pnpm lint`、`pnpm typecheck`、`pnpm test:unit`、`pnpm build`、`pnpm format:check` 通过；Playwright mock E2E `admin-account-terminations.spec.ts`（10 例）与 `campus-account-termination.spec.ts`（7 例）通过。独立审查首轮 0 Blocker / 4 Major / 5 Minor 全部修复，同上下文复审通过（0 Blocker / 0 Major / 0 Minor，见 `docs/review-log.md`）；PR #232 → squash `dccf96e` 已合并（2026-12-22）；PR CI（backend run `51115750645` 2757 passed / 52 skipped，frontend/e2e/secrets 全绿）与 main push CI（backend run `51128345445` 2757 passed / 52 skipped、frontend run `51128345250`、security run `51128345171`）全绿；M5 收尾评审见 `docs/milestone.md` §8.5；TD-590~594 已登记。