# M5-DEL-05 到期删除/匿名化、删除证明与到期 worker 设计简报

- 日期：2026-12-20（M5 第九个功能点）
- 依据：`docs/spec.md` §3.11 DEL-05、§5 数据留存矩阵；`docs/state-machines.md` §2 用户状态、§8 账号删除/撤权；`docs/design.md` §4.5 表结构与 §5.10/§7 安全；`docs/milestone.md` §8；`docs/tech-debt.md` TD-566。
- 前序：`docs/design-briefs/M5-DEL-01-03.md`（PR #218，迁移 `f3a5c7e9b1d2`）、`docs/design-briefs/M5-DEL-04.md`（PR #220，迁移 `b8c0e2f4a6d8`）。
- 分支：`feature/20261220-del-05-expiry-worker`。
- 本点只做到期任务与删除证明后端，不做查询接口/前端（TD-567）、唯一超管 SaaS 复核（TD-564）、APV-05（TD-568），也不做非账号删除场景的按时间留存清理 worker。

## 1. 目标与验收

### 1.1 目标

1. 后台到期任务扫描 `account_termination_requests.status='RETENTION_READONLY'` 且 `retention_end_at <= now` 的申请；`APPEALED`、`FROZEN` 因暂停字段存在而状态不是 `RETENTION_READONLY`，天然不得到期处理。
2. 到期后把账号原地匿名化（`ANONYMIZED`，`users.status='deleted'`），清除直接身份标识、认证凭据、学生/教师档案中的敏感资料，并对 AI 会话/反馈等按 A5 矩阵立即匿名化或删除；审批、请假等合规记录按 3 年留存但断链到匿名化用户 UUID，直接标识快照同步脱敏。
3. 每笔成功到期处理生成一条不可变的 `deletion_proofs` 记录、一份对象存储证据 JSON 和 `account_termination_requests.proof_id`，并写 `deletion_scope_json`；证明包含删除范围哈希、生成时间、备份到期时间（`generated_at + 180 天`）与审计事件。
4. 全流程幂等、可重试、并发收敛：同一申请只会成功处理一次；中途失败回滚数据库并清理已写证据，下次扫描重试；不留下「已匿名化但无证明」或「有证明但未匿名化」的半成品。
5. 审计与证明/日志不含旧登录名、邮箱、姓名、聊天正文或理由原文。

### 1.2 对照验收（spec §3.11 / §5）

- Given 保留期已过且申请状态为 `RETENTION_READONLY`，When 到期任务执行，Then 账号匿名化/删除、生成删除证明、写审计，申请转 `ANONYMIZED`。
- Given 申请处于 `APPEALED` 或 `FROZEN`（即使 `retention_end_at` 已过），When 到期任务执行，Then 不处理，账号保持 `retention_readonly`。
- Given 保留期未到，When 到期任务执行，Then 不处理。
- Given 同一到期申请被任务重复扫描或两个任务并发，Then 只产生一条证明、一条 `anonymized` 事件、一条成功审计，无重复副作用。
- Given 对象存储写入失败或事务提交失败，Then 数据库全部回滚、申请仍为 `RETENTION_READONLY`（可重试），临时证据对象 best-effort 清理。
- Given 账号匿名化成功，When 检查用户表、认证表、档案、AI 数据、审批/请假记录与证明对象，Then 直接身份标识已清除、旧会话不可用、合规记录保留且无明文旧登录名/邮箱/姓名写入证明或审计。
- Given 跨租户，When 任一租户到期任务执行，Then 只影响该租户申请与该租户用户，不触碰其他租户。

## 2. 候选方案与选择

### D1 终态与删除方式：原地匿名化

- **A（选用）原地匿名化，终态 `ANONYMIZED`，`users.status='deleted'`**：
  - 保留 `users` 行作为墓碑（只保留 `id/tenant_id/user_type/创建时间` 等非识别字段），把所有 FK 指向墓碑 UUID；`account_termination_requests`/审批/请假/审计/消息/知识库归属等历史不硬删。
  - 原因：`account_termination_requests.subject_user_id`、审批动作 actor、`leave_requests.student_id`、`ai_feedback.conversation_id` 等多处外键为 `RESTRICT`，且 spec §5 要求审批/请假保留 3 年、审计保留 365 天；物理删用户行会破坏证据链或级联抹掉合规记录。`DELETED` 状态保留给未来「3 年留存到期后的硬删除」能力，本点不使用。
  - 优点：一次事务完成、不依赖大量表改造；既有引用仍可完整追溯且已断直接身份标识；用户 `status='deleted'` 不在登录白名单（登录/刷新只允许 active/retention_readonly），旧 access 因 `token_version+1` 立即 401。
- **B（不选）物理删除 `users` 行并级联清理**：必须重做一批 `RESTRICT`/`SET NULL` 复合外键并删除审批/请假/审计关联，违背 3 年留存与删除证明“可核验”的要求。
- **C（不选）按是否存在业务记录分流 `DELETED`/`ANONYMIZED`**：分支多、测试面翻倍；本申请历史本身就永远引用 subject，永远无法走纯物理删除，实际只会落到 `ANONYMIZED`。

**结论：D1-A。**

### D2 到期 worker 形态与调度

- **A（选用）Arq cron + 服务层单申请单事务**：
  - 新增 `app/termination/expiry.py`，导出 `process_account_termination_expiry(ctx)` 作为 Arq cron 入口；内部调用 `process_due_account_terminations(store=...)`。
  - 平台连接列出全部 `tenants.id`（不只 active，暂停租户也履行数据删除义务），逐租户在租户上下文中查询到期申请，避免跨租户 RLS 绕过；单租户/单申请失败隔离，异常写入本批返回计数并交由下次 cron 重试。
  - 使用 `FOR UPDATE SKIP LOCKED` 逐行锁定，锁内复核状态与截止时间；同一事务完成匿名化、证明行、申请终态、事件、审计；对象存储证据在事务提交前上传，提交失败/异常时回滚并 best-effort 删除对象。
  - 优点：复用现有 `WorkerSettings.cron_jobs` 与 `db_session` 基础设施，无新队列/新进程；数据库约束和行锁保证幂等；无需中间态。
- **B（不选）新增 `PROCESSING` 中间状态 + 两阶段提交**：要新增状态、超时回收与补偿任务，复杂且仍有对象存储与数据库非原子窗口。
- **C（不选）只提供 CLI/HTTP 手动触发**：不满足 spec「到期任务执行」自动闭环。

**结论：D2-A。** 调度：每 5 分钟一次（12 个 cron 点，与既有 KB 扫描看门狗同节奏），`timeout_s=900`；每次扫描按 `(retention_end_at, id)` 升序 keyset 分页、每页 50 条（`EXPIRY_BATCH_SIZE=50`），并在同一次运行内翻页直到无候选（避免永久 skipped/失败行占据队头阻塞后续到期申请；单条失败/跳过不影响同页其他申请）。

### D3 匿名化/删除范围（按 A5 留存矩阵）

所有写操作都限定 `tenant_id`，并只在申请行锁内执行；下表是本点对「到期账号」的确定范围。

| 数据 | 处理 | 说明 |
|---|---|---|
| `users` | 原地匿名化 | `status='deleted'`；`login_id='anon-<user_uuid>'`（≤254，同租唯一）、`display_name=NULL`、`email=NULL`、`password_hash='!deleted-<user_uuid>'`（不可校验通过）、`must_change_password=false`、`mfa_secret_enc=NULL`、`mfa_enabled=false`、`mfa_last_used_step=NULL`、`last_login_at=NULL`、`failed_login_attempts=0`、`failed_login_window_started_at=NULL`、`locked_until=NULL`、`password_changed_at=NULL`、`token_version=token_version+1`、`updated_at=now()` |
| `refresh_tokens` | 撤销活跃家族 | 该用户未撤销且未过期的 refresh：`revoked_at=now()`、`revoked_reason='account_deleted'`；不物理删除（由 30 天清理任务处理）；事务提交后 best-effort 清 Redis 会话标记 |
| 认证附属表 | 删除本人行 | 删除 `password_history`、`password_reset_tokens`、`mfa_recovery_codes`、`user_roles`、`data_scopes(user_id=subject)` 中本人记录 |
| `teachers` / `students` | 删除本人档案 | 含身份证密文/指纹/掩码、姓名、工号/学号；`teachers` 被 `teacher_class_courses` 级联删除；另把 `classes.head_teacher_id/counselor_id = subject` 的引用置空 |
| AI 会话/消息 | 立即匿名化（提前于 180 天） | `conversations`：`title=NULL`、`status='deleted'`；其下 `conversation_messages`：`content=''`、`reasoning_summary=NULL`、`citations_json=NULL`、`status='deleted'`（保留行壳/token 统计）；`chat_traces` 仅保留无正文指标并继续引用墓碑 UUID；`guard_events`/`llm_usage` 无 user_id，不动 |
| `ai_feedback` | 复用 A6 匿名化不变量 | 本人反馈：`user_id=NULL`、`comment=NULL`、`content_snapshot_enc=NULL`、`status='anonymized'`；`ai_feedback_replies` 保留答复正文（合规处理记录），`sender_id` 指向墓碑 UUID |
| 请假记录 | 保留，脱敏直接标识快照 | 本人 `leave_requests`：`student_name='已注销用户'`、`student_no='ANON-<user_uuid 前 12 位>'`、`reason='[已匿名化]'`；`class_name`、日期、天数、状态保留；对应 `leave_requests.id` 的 `approval_requests`：`title='已注销用户 请假申请（<days>天）'`，`payload_json` 同步把 `student_name/student_no/reason` 替换为相同占位 |
| 终止审批单 | 保留，脱敏直接标识快照 | 本申请关联的 `approval_requests`：`payload_json` 的 `subject_login_id` 替换为 `ANON-<user_uuid 前 12 位>`、`subject_display_name='已注销用户'`、移除 `reason` 键；审批动作/步骤/结果保留 |
| 其他业务记录 | 保留，引用墓碑 UUID | `messages`/`message_threads`、`approval_requests`/`approval_steps`/`approval_actions`（非上两项）、`leave_status_history`、`kb_*` 归属列、`import_jobs`、`academic_year_rollovers.operator_user_id` 等不修改；它们通过墓碑 UUID 断直接身份；自由文本（消息正文、审批/请假他人意见、知识库文档）按 3 年/文档生命周期留存，不纳入本点即时清洗（见 TD-573） |
| `audit_logs` | 不修改 | 仅追加表；新写成功审计 metadata 只含 ID、计数、哈希、时间，不含旧登录名/邮箱/姓名/正文/理由 |

`deletion_scope_json` 只记录行为与计数（各表删除/匿名化/脱敏行数、`retained` 表清单、`policy='A5'`、`schema_version=1`），不含任何旧 PII；计数以实际 SQL `rowcount` 入账（含 0 也记录）。

### D4 删除证明表、证据对象与一致性

- **A（选用）**：
  - `deletion_proofs`：`id, tenant_id, request_id, scope_hash, backup_expiry_at, generated_at, evidence_object_key` + `created_at/updated_at`；唯一 `(tenant_id, request_id)`；复合外键 `(request_id, tenant_id) → account_termination_requests(id, tenant_id) ON DELETE RESTRICT`；`scope_hash` 为 64 位 SHA-256 十六进制，`evidence_object_key` 非空 ≤300；FORCE RLS + 租户隔离策略 + `GRANT` 给 `campus_elf_tenant`。
  - `account_termination_requests.proof_id` 可空 UUID，唯一（允许多个 NULL），复合外键 `(proof_id, tenant_id) → deletion_proofs(id, tenant_id) ON DELETE RESTRICT`；新增 CHECK：`status='ANONYMIZED'` 时 `proof_id IS NOT NULL AND deletion_scope_json IS NOT NULL`。
  - 规范 JSON：`json.dumps(scope, sort_keys=True, separators=(",", ":"), ensure_ascii=False)` 的 UTF-8 字节取 SHA-256；对象体同一 JSON，附加 `scope_hash`、`backup_expiry_at`、`generated_at`、`request_id`、`tenant_id`（不含旧 PII）。
  - 对象 key：`account-termination/<tenant_id>/<request_id>/deletion-proof.json`，`application/json`；同申请重试覆盖同一 key。
  - 顺序：申请行锁 → 匿名化 SQL → 组装 scope/hash → 生成 proof_id（`uuid4`）→ 上传对象 → 同事务插入 `deletion_proofs`、更新申请 `status='ANONYMIZED'/proof_id/deletion_scope_json`、写事件/审计 → commit；任一步异常回滚事务并 best-effort 删除刚写对象（删除失败只记脱敏 warning，对象无 PII）。提交成功后不再改证明；`backup_expiry_at = generated_at + timedelta(days=180)`。
- **B（不选）只写数据库证明、不落对象存储**：spec 删除证明含证据对象；审计/对象证据双留痕更可核验。
- **C（不选）先提交数据库再上传对象**：提交后上传失败会留下无证据证明，不可接受。

**结论：D4-A。**

### D5 状态机、事件与审计

- **A（选用）**：
  - 迁移把 `account_termination_events.actor_id` 改为可空，并加 CHECK：`event_type='anonymized'` 必须 `actor_id IS NULL`，其余事件 `actor_id IS NOT NULL`（继续保留原复合外键 `(actor_id, tenant_id) → users`，NULL 时 MATCH SIMPLE 不校验）。`event_type` CHECK 扩展为已有 8 类 + `anonymized`。
  - 成功写事件：`request_id`、`event_type='anonymized'`、`actor_id=NULL`、`reason=NULL`、`idempotency_key=NULL`。
  - 成功写审计：`action='school.account_termination.anonymized'`、`resource_type='account_termination_request'`、`resource_id=request_id`、`actor_realm='system'`、`actor_id=NULL`、`tenant_id=tenant_id`、`result='success'`；metadata 含 `subject_user_id`、`proof_id`、`scope_hash`、`backup_expiry_at`、`replaced_user_status='retention_readonly'`、`final_user_status='deleted'`、`counts`（与 scope 同数字）、`notified=false`（不向已删除账号发消息）。审计正文不含 PII。
  - 到期判断只看 `status='RETENTION_READONLY' AND retention_end_at <= now`；`APPEALED`/`FROZEN` 不在查询条件内（冻结/申诉暂停由 DEL-04 顺延 `retention_end_at` 保证）。
  - 异常：申请行锁内发现用户不存在/`users.status != 'retention_readonly'` 时不改任何数据、不写业务审计，只记脱敏 warning 并计入 `skipped`（保留在 `RETENTION_READONLY` 供人工核查）；对象/数据库异常回滚并计入 `failed`，下次 cron 重试。
- **B（不选）worker 借被处理人 `actor_id` 写事件**：会把系统动作误记成用户自己操作，且匿名化后语义更错。
- **C（不选）为系统建固定租户用户**：引入额外身份与权限面，FK/审计口径都复杂。

**结论：D5-A。**

### D6 并发、幂等与锁序

- **A（选用）行锁优先 + 唯一约束兜底**：
  - 查询 `select id, retention_end_at from account_termination_requests where tenant_id=:tid and status='RETENTION_READONLY' and retention_end_at <= now() order by retention_end_at, id limit :batch`（无锁分页；带 keyset 游标翻页）取候选后，逐申请在 `_process_expired_request` 内先 `select ... for update skip locked` 锁申请行并复核状态/截止；复用/冻结/申诉接口同样先锁申请行，因此与 worker 天然互斥：先到者成功，后到者看到新状态分别拒绝（`NOT_APPEALABLE`/`NOT_FREEZABLE` 等）或跳过。
  - 取工期申请后 `select ... from users where id=:subject and tenant_id=:tid for update` 锁用户行，避免与账号启停/登录并发改写；锁序固定为「申请行 → 用户行」。
  - 唯一约束 `deletion_proofs(tenant_id, request_id)` 与申请 `proof_id` 唯一兜底；终态申请不再被扫描，重复执行返回 0。
  - 第二 worker 遇到 `SKIP LOCKED` 跳过正在处理行；不会出现双成功。若极端情况下提交时撞唯一约束，整个事务回滚，按 failed 计入，下轮看到终态跳过。
- **B（不选）仅靠 Redis 分布式锁**：Redis 故障/过期会导致重复执行，数据库行锁才是事实来源。

**结论：D6-A。** 新增部分索引 `ix_account_termination_requests_due (tenant_id, retention_end_at) WHERE status='RETENTION_READONLY'` 支撑每租户到期扫描。

### D7 迁移与文档

- 新迁移（down_revision `b8c0e2f4a6d8`）：
  1. 建 `deletion_proofs`（复合 FK、唯一、CHECK、索引、FORCE RLS、租户策略、GRANT）；
  2. `account_termination_requests` 加 `proof_id`（可空、唯一）+ 复合 FK + `ANONYMIZED` 证明字段一致性 CHECK；建到期部分索引；
  3. `account_termination_events.actor_id` 改为可空 + 事件类型/actor 配对 CHECK + event_type 扩展 `anonymized`；
  4. `downgrade` 逆向删除 CHECK/索引/列/表、恢复 `actor_id NOT NULL` 与旧 CHECK（先确保无 `anonymized` 事件或迁移内明确清理顺序，测试用新库回环）。
- 同步更新：`docs/design.md` §4.2/§4.5 表说明与落地注记、`docs/state-machines.md` §8、`docs/test-plan.md` BS-30/31/32/38、`docs/handoff.md` §1、`README.md` 当前状态、`docs/review-log.md`、`docs/tech-debt.md`（TD-566 完成 + 新增 TD）。
- 不新增权限码：worker 是系统任务，无 HTTP 端点；`school.account_termination.anonymized` 为审计动作名不是权限码。

### D8 明确不在本点（登记 TD）

- **TD-572**：非账号删除触发的按时间留存清理（AI 会话/消息 180 天、Langfuse trace 180 天、审批/请假 3 年到期匿名化、审计 365 天 WORM 归档、上传文件文档生命周期清理）仍未实现；本点只处理到期账号的立即匿名化/删除。
- **TD-573**：合规留存记录中的自由文本（站内信正文、审批/请假他人意见等）随墓碑 UUID 保留，不做全文关键词/语义脱敏；直接标识快照（姓名/学号/登录名/邮箱）已处理。
- **TD-574**：`DELETED` 终态与 3 年留存到期后的物理硬删除/匿名化清理未实现；本点统一落 `ANONYMIZED`。
- **TD-575**：备份 180 天到期删除依赖运维备份生命周期（NFR-03/BS-38），本点只在证明中记录 `backup_expiry_at`，不在应用内删备份/WAL；恢复演练与备份端到端验证留 M6/运维。

## 3. 实现顺序（数据 → 服务 → 调度 → 测试）

1. 数据层：`DeletionProof` 模型、`AccountTerminationRequest.proof_id`、事件 `actor_id` 可空与 `anonymized` 类型；迁移（含 RLS/GRANT/索引/CHECK）与 `models/__init__.py` 导出；先写迁移回环测试。
2. 服务层：`app/termination/expiry.py`（规范 JSON/hash、范围统计、单申请匿名化、证明对象写入/清理、批量扫描入口），复用现有 `db_session`、`TenantScopedRepository` 或受控租户过滤 SQL、`append_audit`、对象存储抽象；对裸 SQL 在 `test_bare_sql_scope_guard_unit.py` 登记豁免并解释租户边界。
3. 调度层：`WorkerSettings.cron_jobs` 注册 `process_account_termination_expiry`（每 5 分钟，timeout 900s），补 `test_worker_settings.py` 断言。
4. 测试与文档：按 §4 补单测/集成/业务场景/迁移回环/静态门禁，再回写文档，发起独立只读审查。

## 4. 测试策略

- **单元**：规范 JSON 键序/编码稳定与 `scope_hash` 可复算；`backup_expiry_at = generated_at + 180 天`；到期筛选纯逻辑；`WorkerSettings` cron 12 条且 timeout/名称正确；证明对象体不含旧 PII（构造假用户数据验证）。
- **集成（真实 PG/RLS + 本地对象存储）**：
  - 到期 `RETENTION_READONLY`：账号 `status='deleted'`、登录/刷新被拒、旧 access 401、`login_id/email/display_name/password_hash/mfa` 清空、`token_version+1`、活跃 refresh 撤销 `account_deleted`；`password_history/password_reset_tokens/mfa_recovery_codes/user_roles/data_scopes` 清空；`teachers`/`students` 档案删除、`classes` 引用置空；会话/消息脱敏、反馈变量满足匿名化不变量；请假/审批记录保留且直接标识快照已替换；终止审批 payload 的 `subject_login_id/subject_display_name/reason` 已脱敏；申请 `ANONYMIZED + proof_id + deletion_scope_json`、`deletion_proofs` 行、证据对象可读且 `sha256(canonical(scope)) == scope_hash`、`backup_expiry_at - generated_at == 180 天`、审计 `school.account_termination.anonymized`（`actor_realm=system`, `actor_id=NULL`）、事件 `anonymized`（`actor_id=NULL`）。
  - 不改：未到期、`APPEALED`、`FROZEN`（即使把 `retention_end_at` 回填过期）、终态申请、其他租户同用户数据。
  - 幂等/并发：重复运行 0 处理无新增证明/事件/审计；两个并发 worker 只一次成功；对象存储 `put` 失败回滚（申请仍 `RETENTION_READONLY`、无证明/事件/审计、用户/档案/AI 数据未改），修复后重试成功；事务内注入异常回滚；用户状态异常时跳过且无副作用。
  - 迁移：新库 `upgrade head → downgrade -1 → upgrade head → alembic check`；只读核对 FORCE RLS、策略、GRANT、CHECK、部分索引。
- **业务场景（真实基础设施）**：自助/管理员撤权 → 审批通过 → 只读 →（可选冻结/解冻顺延）→ 把 `retention_end_at` 调至过期 → 调 `process_account_termination_expiry` → 账号匿名化、用户无法登录、证明与审计链完整、租户 B 不受影响；断言数据库状态、对象存储、审计事件，不只断言 HTTP/字段存在。
- **回归**：既有终止单测（15）、终止集成（17）、业务场景（4）、RBAC/关联守卫/裸 SQL 守卫、WorkerSettings 单测必须全绿；静态门禁 `ruff check app tests scripts alembic`、`mypy app tests`、`bandit -q -r app -x tests`、`alembic check`。PR CI 与 main push CI 必须全绿。

## 5. 预判技术债（登记 `docs/tech-debt.md`）

- TD-566：本点实现后标记「已完成（M5-DEL-05，附 PR/提交/CI）」。
- TD-572：非账号删除场景的按时间留存清理（AI 180 天/审批请假 3 年/审计 WORM/文件生命周期）未实现。
- TD-573：合规留存记录中的自由文本与墓碑 UUID 保留，不做全文脱敏。
- TD-574：`DELETED` 终态与 3 年到期后的物理硬删除未实现。
- TD-575：备份 180 天到期删除与恢复演练由运维/NFR-03 承担，应用只落证明日期。
- 若审查发现「审批 payload/title、请假快照的 JSONB 清洗」超出单点复杂度，按实际取舍追加 TD 并写清去向，不静默省略。

## 6. 高风险确认

本功能点涉及**删除/匿名化、租户隔离、认证会话失效、状态机不可逆终态、对象存储证据与审计**，按 `AGENTS.md` §11 需先确认简报再编码。请确认是否按 D1–D8 口径实施；确认后我将按上述顺序编码、跑测试与静态门禁、做独立只读审查、开 PR 并等 CI 全绿后合并。

## 7. 实现落地注记（2026-12-20）

- 已按 D1–D8 实现：迁移 `c4e6a8b0d2f1`（`deletion_proofs`、请求 `proof_id`/一致性 CHECK/到期部分索引、事件 `actor_id` 可空/`anonymized`/语义 CHECK），`app/termination/expiry.py`（服务 + cron 入口），`WorkerSettings.cron_jobs` 12 个每 5 分钟 CronJob（timeout 900s、`unique=True`，不进 `functions`），`models/__init__.py` 导出 `DeletionProof`，裸 SQL 守卫登记 `expiry.py` 18 模块豁免。
- 细则口径：墓碑登录名 `anon-<uuid>`、密码哈希 `!deleted-<uuid>`、假学号 `ANON-<uuid.hex[:12]>`；`scope.counts` 固定 16 键含 0，`scope.actions` 为 11 项域→动作映射（终态/替换前状态见审计 metadata 与请求状态，前缀与 180 天备份留存为固定规则）；`scope.retained` 为 25 张主要留存表清单（非穷尽，其余表同样仅保留墓碑 UUID 引用）。
- 终止审批 payload 清理取「同一主体所有终止申请关联的审批单」，比 D3「本申请关联」略宽：同一主体所有直接标识快照均需去标识，避免历史申请残留旧登录名/姓名/理由；其余审批不改。证据对象为 scope 顶层字段 + `scope_hash`/`generated_at`/`backup_expiry_at`/`request_id`/`tenant_id` 平铺（不嵌套 `scope`）。
- 修复项：将认证副表删除从动态表名 f-string 改为静态 SQL 元组，消除 bandit B608（失败原因：`delete from {table}` 触发 Medium 告警；改为固定 SQL 常量后 `bandit -q -r app -x tests` 与 `bandit -q -r alembic -s B608` 均通过）。
- 本地验证：`tests/test_termination_expiry_unit.py` 7 passed（含 50+ 条 keyset 翻页）；`tests/integration/test_account_termination_expiry.py` 9 passed（含非 hex `scope_hash` CHECK 拒绝与同时间戳 keyset 翻页不重不漏）；`tests/business/test_bs_m5_del_termination.py` 新增业务场景 1 passed；受影响回归与迁移/RBAC 集合通过；迁移往返/RLS/GRANT（`deletion_proofs` 仅 SELECT/INSERT）/约束/`alembic check` 通过；ruff/mypy/bandit 通过。
- 独立审查（2026-12-20）首轮 0 Blocker / 1 Major（`deletion_proofs` 原误授 UPDATE/DELETE，已收紧为只追加 SELECT/INSERT 并同步迁移测试）/5 Minor（scope.actions 文档口径、scope_hash 非 hex CHECK、retained 清单非穷尽、limit 50 队头阻塞改 keyset 翻页、循环 FK 排序告警登记 TD-576；并明确终止事件理由/冻结理由归 TD-573）均已处置，待复审。
- 新登记 TD-572..TD-575、TD-576，TD-566 标已完成（PR/CI 合并后补事实）；不宣称 M5 验收通过。