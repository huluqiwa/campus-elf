# M5-DEL-04 申诉与冻结/恢复 设计简报

> 对应：`docs/spec.md` §3.11 DEL-04；`docs/state-machines.md` §8；`docs/milestone.md` §8.2/§8.4；
> 前序：`docs/design-briefs/M5-DEL-01-03.md`（已合并 PR #218，迁移 `f3a5c7e9b1d2`）。
> 本点只做 **申诉提交/处理、冻结/解冻（复核恢复/延长）**；到期删除/匿名化/删除证明/worker 仍归 DEL-05（TD-566），
> 查询接口与前端页面（TD-567）、平台 SaaS 复核（TD-564）、APV-05（TD-568）不在本点。
> 2026-12-20 用户已明确「开始下一步 / 按你说的办」，按既定流程自主推进本功能点；涉及高风险删除状态机，落地口径全部在本简报显式记录，独立只读审查按本简报对照 diff。

## 1. 目标与验收

### 1.1 目标
1. 保留期只读账号（`users.status='retention_readonly'`，申请状态 `RETENTION_READONLY`）可提交一次申诉：
   申请进入 `APPEALED`，倒计时暂停，通知持申诉处理权限的管理员。
2. 管理员对 `APPEALED` 做复核：**维持** → 回 `RETENTION_READONLY` 并顺延暂停时长；**撤销** → 申请 `REJECTED`、
   账号恢复 `active`、强制重新登录并通知。
3. 管理员可冻结 `RETENTION_READONLY` 申请 → `FROZEN`（暂停倒计时，账号仍只读）；复核后可解冻回
   `RETENTION_READONLY`，按暂停时长顺延保留期截止时间，并可选额外延长 `extend_days`（0–30 天）。
4. 所有写操作：服务端权限校验、租户边界、行锁状态机、必填 `Idempotency-Key` + 唯一约束、事件历史、审计、
   拒绝审计；保留期只读门禁只额外放行本人申诉这一个 POST 路径。
5. 通知：申诉提交通知管理员；维持/撤销/冻结/解冻通知被处理人。被处理人仍是只读态时，系统模板通知必须能投递，
   但不放宽普通消息发送接口的收件人规则（收窄 TD-569 范围）。

### 1.2 对照验收（spec §3.11 / state-machines §8）
- Given 管理员撤权并审批通过进入保留期，When 被撤权人提交申诉，Then 状态 `APPEALED`、倒计时暂停、管理员收到站内信、写审计。
- Given `APPEALED`，When 管理员维持，Then 回 `RETENTION_READONLY`，`retention_end_at` 顺延申诉暂停时长，账号仍只读，通知+审计。
- Given `APPEALED`，When 管理员撤销，Then 申请 `REJECTED`、`users.status='active'`、`token_version+1`、撤销活跃刷新令牌并清 Redis 会话，通知+审计；旧只读令牌 401，重新登录可正常写。
- Given `RETENTION_READONLY`，When 管理员冻结，Then `FROZEN`、`freeze_started_at/freeze_reason` 落库、倒计时暂停、账号仍只读、通知+审计。
- Given `FROZEN`，When 管理员解冻（可选延长），Then 回 `RETENTION_READONLY`，截止时间=原截止+暂停时长+延长天数，字段清理，通知+审计。
- Given 保留期内（含 `APPEALED`/`FROZEN`），When 访问非白名单写接口，Then 仍 403 `ACCOUNT_RETENTION_READONLY` 并审计。
- Given 跨租/无权限/非法状态/缺幂等键/理由非法，Then 拒绝且写对应 denied 审计（403/404/409/422），无业务副作用。
- 本点不实现到期删除/查询接口/前端（保持未提前删除；DEL-05 接入时会以 `retention_end_at` 为到期判断）。

## 2. 候选方案与选择

### D1 申诉入口与权限码
- **A（选）**：C 端本人入口 `POST /api/v1/campus/account-termination/appeal`（无 id，取本人当前进行中申请）；新增权限码
  `campus.account_termination.appeal`，出厂默认授予全部租户内置角色（校方超管全量、校方管理员/教师B端显式加、学生/教师C端按 module=campus 自动获得）；
  存量租户由迁移给仍有权限记录的内置角色补授一次（已被运营清空的内置角色不复活，遵循 TD-150），自定义角色需管理员显式授予。
- B：复用 `campus.account_termination.request`。省一个新码，但该码默认只给学生/教师C端，校方管理员/教师B端被撤权后无法申诉，且语义是「申请删除」不是「申诉」。
- C：按 `design.md` 旧占位放 `/school/account-terminations/{id}/appeal`。B 端路径与 C 端被撤权人身份不符，且用户拿不到申请 id（查询接口未交付）。
- **结论**：选 A。理由：保留期内任何被处理账号都能凭本人身份申诉，服务端再校验「本人 + 当前 RETENTION_READONLY」；同步更新 `catalog.py`、`rbac-matrix.md`、节点测试与迁移数据补授。

### D2 倒计时暂停与顺延
- **A（选）**：`account_termination_requests` 新增 `appeal_submitted_at`；冻结继续用既有 `freeze_started_at/freeze_reason`。
  申诉/冻结时记暂停起点；恢复（维持/解冻）时用 `now - 暂停起点` 计算暂停时长，顺延 `retention_end_at`，随后清空暂停字段；
  `unfreeze` 可带 `extend_days`（0–30），在顺延基础上再加天数。恢复后 `retention_end_at > retention_start_at` 恒成立。
- B：新增累计暂停秒数列。能抗多次暂停，但本状态机天然一次只允许一个申诉/冻结周期且都回到 `RETENTION_READONLY`，多一列冗余。
- C：从事件表重算。少一列但每次恢复都要扫历史，且并发/时钟回溯难保证幂等。
- **结论**：选 A。数据库 CHECK 收紧：`APPEALED` 必填 `appeal_submitted_at` 且冻结字段为空；`FROZEN` 必填 `freeze_started_at/freeze_reason` 且 `appeal_submitted_at` 为空；`RETENTION_READONLY`/`REJECTED` 等无暂停字段。

### D3 冻结/复核端点与状态动作
- **A（选）**：分离端点，各自挂单一权限码与状态校验：
  - `POST /api/v1/school/account-terminations/{id}/freeze`（`school.account_termination.freeze`）→ `FROZEN`；
  - `POST /api/v1/school/account-terminations/{id}/unfreeze`（`school.account_termination.freeze`）→ `RETENTION_READONLY`，可选 `extend_days`；
  - `POST /api/v1/school/account-terminations/{id}/appeal-review`（`school.account_termination.appeal`）body `decision: maintain|revoke` → `RETENTION_READONLY`/`REJECTED`。
  状态不符分别 409：`ACCOUNT_TERMINATION_NOT_FREEZABLE` / `NOT_FROZEN` / `NOT_APPEALED`；申诉入口不符 409 `ACCOUNT_TERMINATION_NOT_APPEALABLE`。
- B：单 `review` 端点按 action 分发并动态选权限。路径少但路由清单只能声明多码，权限语义糊，独立审查难对照。
- **结论**：选 A。理由：权限码一一对应端点，路由鉴权清单可直接机器校验；审核理由/冻结理由必填 1–500 字（422 `ACCOUNT_TERMINATION_REASON_INVALID`）；`extend_days` 0–30（越界 422 `ACCOUNT_TERMINATION_EXTEND_INVALID`）。

### D4 幂等实现
- **A（选）**：`account_termination_events` 加 `idempotency_key/request_hash`，部分唯一索引 `(tenant_id, actor_id, idempotency_key) WHERE idempotency_key IS NOT NULL`；
  四个新写端点全部必填 `Idempotency-Key`；先锁申请行再按 key 查事件：同键同指纹（scope+actor+termination_id+reason+extend_days/decision）返回 200 + `replayed=true`，同键异指纹 409 `IDEMPOTENCY_KEY_REUSED`；并发靠行锁 + 唯一索引兜底，四端点均捕获 `IntegrityError` 写拒绝审计并译 409 `IDEMPOTENCY_KEY_REUSED`。
- B：复用通用 `idempotency_keys` 表。需要额外清理/过期语义，且与终止状态机事件割裂，回放时仍要查状态。
- **结论**：选 A。事件本身即状态历史，幂等键随事件同事务写入，无额外表。

### D5 只读收件人通知与发送者
- **A（选）**：`create_tenant_message_in_session` 增加仅关键字参数 `allow_retention_readonly_receiver: bool = False`；
  仅终止服务在系统模板通知（维持/冻结/解冻/撤销前或后）显式传 True，允许 `receiver.status='retention_readonly'`；
  普通 `send_tenant_message`/`send_platform_message`/C 端发送不传，继续拒绝只读收件人（仅收窄 TD-569，不整体放宽）。
  申诉提交通知：收件人=同租持有 `school.account_termination.appeal` 的 active 用户，排除本人与发送者；发送者优先原审批人 `approved_by`（须 active），
  否则取首个其他 active 管理员；没有可用收件人/发送者时降级 `notified=false` + `notify_skipped_reason`（不阻断申诉主流程）。
- B：放开消息域允许只读收件人。会违背 TD-569 的普通消息限制，扩大面太大。
- C：只写 outbox 不写站内信。用户端看不到通知，不满足「通知」验收。
- **结论**：选 A。通知正文不含理由/登录名/邮箱；审计只写事件码、id、状态前后值与 `notified/message_id/notify_skipped_reason`，不落理由原文（理由仅入事件表，≤500 字）。通知消息幂等键按「本次状态迁移事件 id」生成（被处理人通知 `account-termination-{event_type}-{event_id}`，申诉管理员通知 `account-termination-appealed-{event_id}-{receiver_id}`），保证维持后再次申诉/解冻后再次冻结等合法周期可重复发送；事件与通知同事务，事件 add 已 flush 取 id。

### D6 账号状态与恢复
- 保留期、`APPEALED`、`FROZEN` 全程保持 `users.status='retention_readonly'`（state-machines：冻结不是禁止登录，账号仍只读）。
- 仅申诉撤销（`APPEALED → REJECTED`）恢复 `users.status='active'`：同事务 `token_version+1`、把未撤销未过期 refresh 家族置 `revoked_reason='admin_revoke'`，提交后 best-effort 清 Redis 会话；旧只读 access 立即 401，用户重新登录获得正常写权限。
- 冻结/解冻/维持不动 `users.status` 与 `token_version`。

### D7 迁移与 RBAC 既有租户
- 新迁移 `b8c0e2f4a6d8`（down_revision `f3a5c7e9b1d2`）：
  1. `account_termination_requests` 加 `appeal_submitted_at`，重建 `ck_account_termination_requests_retention_fields_consistent`（含 APPEALED/FROZEN 暂停字段约束）；
  2. `account_termination_events` 加 `idempotency_key/request_hash` + 长度 CHECK + 部分唯一索引，扩展 `event_type_valid` 为
     `submitted/approved/rejected/appealed/appeal_maintained/appeal_revoked/frozen/unfrozen`；
  3. 调用 `sync_rbac_definitions_sync` 落新权限码，并给存量仍有权限记录的内置租户角色（`school_super_admin/school_admin/teacher_b_end/student/teacher`）补授一次 `campus.account_termination.appeal`（`ON CONFLICT DO NOTHING`，已有清空配置的内置角色不复活以保持 TD-150 语义，不碰自定义角色与其它权限）。
  降级恢复旧 CHECK、删列/索引。
- 默认角色矩阵：超管全量含新码；校方管理员/教师B端默认加该码（仅本人申诉能力）；学生/教师C端自动含。自定义角色默认不含，记入 TD 并在文档注记。

## 3. 实现顺序（数据 → 服务 → 接口 → 测试）
1. 数据层：模型常量/字段/约束/索引 + 新 Alembic 迁移 + `catalog.py`/`seeds.py`/`rbac-matrix.md`。
2. 认证/消息支撑：`principal.py` 只读白名单加申诉路径；`messaging/service.py` 加只读收件人显式开关。
3. 服务层 `app/termination/service.py`：常量/视图、纯函数（暂停顺延、请求指纹）、事件幂等查询、`submit_self_appeal`、`freeze_termination`、`unfreeze_termination`、`review_appeal`、通知辅助与拒绝审计。
4. 接口 `app/api/account_terminations.py`：四个新端点 + Pydantic 请求模型（理由/decision 由服务层校验保持统一错误信封）+ 响应沿用 `AccountTerminationResponse`（HTTP 200，`replayed` 标记）。
5. 测试（先红后绿）：
   - 单元：`tests/test_termination_unit.py` 补顺延纯函数、指纹、只读白名单允许申诉且其它 POST 仍 403；
   - 集成：`tests/integration/test_account_termination.py` 补申诉提交/幂等/重复、维持顺延、撤销恢复 active+令牌失效、冻结/解冻+延长、只读通知投递、跨租/无权限/状态冲突/拒绝审计、并发同键重放；
   - 业务场景：`tests/business/test_bs_m5_del_termination.py` 补 2 条完整链路（对应 `docs/test-plan.md` BS-31 申诉维持/撤销恢复、BS-32 冻结复核延长），断言 DB 状态、事件、通知、审计、令牌、Redis 会话。
6. 静态门禁：ruff/mypy/bandit、`alembic check`、迁移 downgrade↔upgrade 回环、`test_route_permission_manifest_unit`、`test_rbac_matrix_unit`、`test_bare_sql_scope_guard_unit`（若新增裸 SQL 模块需登记或复用 `termination/service.py` 豁免）。
7. 文档回写：`design.md` 表结构/接口/落地注记、`test-plan.md` 业务场景、`handoff.md`、`README.md`、`review-log.md`、`tech-debt.md`（TD-565 标已完成；新增自定义角色申诉权限缺口与单管理员通知降级 TD 条目）。
8. 独立只读审查（复用 `o_000zJhm5Ras`）→ 修复 → commit → PR → CI 全绿 → squash 合并 → 删分支 → main CI 确认。

## 4. 测试策略与预期断言
- 单元：`adjust_retention_end`（暂停 0/正时长、延长 0/正、边界）、`transition_fingerprint`、`_is_readonly_path_allowed`。
- 集成（真实 PG + Redis + 租户 RLS 角色）：
  - 申诉：200/`APPEALED`/`appeal_submitted_at` 非空/事件 `appealed`/管理员站内信/审计 `campus.account_termination.appealed`/用户仍只读；同键同载荷重放 `replayed=true` 只 1 条事件；同键异载荷 409；缺键/非法理由/非保留期 422/409 + denied 审计。
  - 维持：回 `RETENTION_READONLY`，`retention_end_at` 顺延 `now-appeal_submitted_at`，暂停字段清空，事件 `appeal_maintained`，只读收件人收到模板消息，审计成功；仍受只读门禁。
  - 撤销：`REJECTED`，`users.status='active'`、`token_version+1`、refresh 令牌 `revoked_reason='admin_revoke'`、Redis 会话删除、通知/事件/审计；旧 access 401，新登录写接口可用。
  - 冻结/解冻：`FROZEN` 字段落库、账号仍只读、通知投递；`unfreeze(extend_days=2)` 新截止=原截止+暂停+2 天，字段清空、事件 `unfrozen`、审计；非法 extend 422。
  - 拒绝：无对应权限 403；跨租 id 404 + denied 审计；错误状态 409；`FROZEN` 不可申诉。
- 业务场景（真实栈）：BS-31/BS-32 两条用例（管理员提交→审批通过→被撤权人申诉→管理员维持→冻结→复核延长→恢复只读；申诉撤销恢复 active 并可正常写入）；同时断言通知表、事件表、审计表、refresh_tokens、users。
- 回归：既有 `test_account_termination.py`、`test_leave_approval.py`、`test_auth_*`、`test_message_center.py`、路由/RBAC/裸 SQL 守卫、`test_bs_m5_del_termination.py`。

## 5. 预判技术债
- 自定义角色默认没有 `campus.account_termination.appeal`，若某用户只挂自定义角色且管理员未授权则无法申诉 → 新增 TD：可考虑「本人申诉」改为仅认证+服务层本人校验，或角色同步口径统一。
- 单管理员租户中，原审批人可能是唯一持申诉处理权限者，站内信因不能给自己发送而降级 `notified=false`（审计留痕）→ 与 TD-567 前端提醒/运维文档一并处理，或后续引入系统发送者。
- 冻结/撤销撤销 refresh 家族沿用 DEL-03 批量 UPDATE 未取 per-user 锁的小窗口（已有 design.md 注记），不重复登记。
- TD-569 继续保留但注记已收窄：仅系统终止模板通知显式允许只读收件人，普通消息发送仍只允许 active。
- 查询接口/前端文案/管理员列表状态展示仍归 TD-567；DEL-05 到期删除、删除证明、worker 仍归 TD-566；APV-05 仍归 TD-568。

## 6. 决策记录（待确认假设显式化）
- 申诉理由必填 1–500 字（与审批驳回理由同口径）；复核/冻结/解冻理由同样必填 1–500 字。
- `extend_days` 默认 0（仅恢复暂停时长），范围 0–30 天；超过 422。
- 申诉仅可从 `RETENTION_READONLY` 发起一次；`APPEALED`/`FROZEN` 状态下再次申诉 409（冻结需先解冻）。
- 通知发送失败按既有 MSG-05 四类白名单降级留痕（含只读收件人开关开启后正常写入）；其余消息错误整笔回滚。
- 所有新端点成功返回 200 + 既有响应体（`status/retention_start_at/retention_end_at/.../replayed`），新建状态变更不额外返回 201。