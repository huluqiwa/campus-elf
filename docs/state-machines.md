# 校园陪伴精灵 — 状态机（state-machines.md）

| 项 | 内容 |
|---|---|
| 版本 | v1.0 |
| 日期 | 2026-10-19 |
| 状态 | 待用户确认 |
| 规则 | 所有状态流转必须服务端校验、事务内更新、写审计；非法流转返回 409/403 |

---

## 1. 租户生命周期

```text
PENDING → ACTIVE → SUSPENDED → ACTIVE
   │         │
   └→ REJECTED
             └→ DELETED（二期，不在 MVP）
```

| 当前 | 事件 | 目标 | 守卫/副作用 |
|---|---|---|---|
| PENDING | 审核通过 | ACTIVE | 生成学校编号/超管账号/邮件；审计 |
| PENDING | 审核拒绝 | REJECTED | 理由必填；学校可查看；审计 |
| ACTIVE | 平台暂停 | SUSPENDED | 禁止登录/写入；保留数据；通知 |
| SUSPENDED | 恢复 | ACTIVE | 恢复登录；审计 |
| ACTIVE | 注销（二期） | DELETED | 合规清理；不在 MVP |

---

## 2. 用户状态

```text
ACTIVE → LOCKED → ACTIVE
ACTIVE → RETENTION_READONLY → DELETED / ANONYMIZED（DEL-05 到期 worker 落 ANONYMIZED，users.status='deleted'）
ACTIVE → DISABLED
```

| 状态 | 能力 |
|---|---|
| ACTIVE | 正常登录/读写（按权限） |
| LOCKED | 登录失败锁定；到期自动解锁/管理员解锁 |
| RETENTION_READONLY | 可登录；只能申诉/只读；所有写接口 403 |
| DISABLED | 不可登录；token 撤销 |
| DELETED/ANONYMIZED | 不可登录；数据按留存矩阵处理（DEL-05：原地墓碑匿名化，删除全部认证凭据，业务记录按 A5 留存并断直接标识） |

---

## 3. 知识库文档版本

```text
DRAFT → UPLOADED → SCAN_FAILED
           │    └→ PENDING_APPROVAL
           └─（扫描瞬时故障：保持 UPLOADED，看门狗补投）
PENDING_APPROVAL → REJECTED
                 └→ APPROVED
APPROVED → BUILDING → READY / FAILED
READY → TESTING → TEST_PASSED / TEST_FAILED
TEST_PASSED → PUBLISHED
PUBLISHED → OFFLINE
PUBLISHED → DELETED
PUBLISHED → NEW_VERSION → PENDING_APPROVAL
```

| 当前 | 事件 | 目标 | 守卫/副作用 |
|---|---|---|---|
| UPLOADED | ClamAV 通过 | PENDING_APPROVAL | 落 `scan_engine`/`scanned_at`；可提交审批 |
| UPLOADED | ClamAV 检出感染 | SCAN_FAILED | 先复制到同版本目录 `quarantine/` 留证、再删除原件；`scan_signature` 落库；不得提交审批 |
| UPLOADED | 对象 SHA-256 与登记值不符 | SCAN_FAILED | 不扫描、不放行；`scan_error_code=HASH_MISMATCH` |
| UPLOADED | 扫描瞬时故障（ClamAV 不可用/超时/协议异常、对象不可读、隔离复制失败） | UPLOADED | fail-closed：不迁移，累计 `scan_attempts` + `scan_error_code`；看门狗每 5 分钟按尝试序号补投 |
| PENDING_APPROVAL | 审批通过 | APPROVED | 审批记录；可构建 |
| PENDING_APPROVAL | 审批拒绝 | REJECTED | 理由必填；不可构建 |
| APPROVED | 创建构建 | BUILDING | 仅一个活跃任务；未审批 409 |
| FAILED | 重试 | BUILDING | attempt+1 不覆盖历史；只有 FAILED 可重试（retry 端点） |
| BUILDING | 构建成功 | READY | 分块/向量就绪；可测试 |
| BUILDING | 构建失败 | FAILED | 错误码；可重试 |
| READY | 运行测试 | TESTING | 草稿配置+标记会话 |
| TESTING | 通过 | TEST_PASSED | 可发布 |
| TESTING | 失败 | TEST_FAILED | 不可发布；失败样例入回归 |
| TEST_PASSED | 发布 | PUBLISHED | alias 切换；新会话用新版本 |
| PUBLISHED | 下线 | OFFLINE | 新会话不可用；旧会话保留 |
| PUBLISHED | 删除 | DELETED | 软删；旧会话保留至结束/7 天 |
| PUBLISHED | 原文/结构修改（重传、重切块、增删块） | NEW_VERSION | 新版本 PENDING_APPROVAL；旧版本在线 |
| PUBLISHED | 块级文本校正（KB-10） | DERIVED | 派生版本（`derivation_type=chunk_edit`）→ 超管确认 → 派生构建；旧版本在线 |
| APPROVED/READY/TEST_PASSED | 块级文本校正 | DERIVED | 同上；派生版本沿用源版本已确认 ACL |
| READY/APPROVED | ACL 未确认（`acl_confirmed=false`） | 拒绝 | 构建/发布返回 409 `ACL_UNCONFIRMED`（K4，fail-closed） |
| 任意 | ACL 变更 | 同状态 | 即时生效（不受会话固定版本保护）；审计前后值 |
| PUBLISHED | 仅标签/描述修改 | PUBLISHED | 免审；审计前后值 |

**不变量**
- 未 APPROVED 不得创建构建任务；READY 的内容变更走 KB-05 再上传新版本（READY 无出边）；FAILED → BUILDING 仅经 retry 端点（KB-03A）；看门狗对心跳超时的 BUILDING 标记 FAILED/STALE（可重试），对滞留 QUEUED 重投（KB-03A）；
- 未 APPROVED 不得创建构建任务；派生版本（K5）以"超管确认"替代平台审批，但同样不得原地修改源版本。
- TEST_PASSED 才能发布；派生版本与初始版本走同一发布/回滚路径。
- 同一文档版本最多一个活跃构建任务。
- 发布/回滚只切 alias，不修改分块内容。
- 原文/结构修改必须新版本；块级文本校正必须走派生版本（不可原地改已发布版本的块）。
- 块编辑不得增删块、改变父子结构与父块归属；`base_hash` 冲突即 409。
- 版本必须有已确认的 ACL 才能构建/发布（K4 fail-closed）。
- **不新增 `SCANNING` 状态**：`UPLOADED` 同时表示「等待扫描 / 扫描重试」，对外由派生字段 `scan.state`（pending/error/passed/infected/skipped）表达。
- 只有 `PENDING_APPROVAL` 可提交审批（`assert_submittable`）；`UPLOADED`（扫描中或重试）与 `SCAN_FAILED` 一律不可。
- 开发旁路只在 `development`/`test` 可用：`DEV_SKIP_FILE_SCAN=true` 上传即 `PENDING_APPROVAL` 并标 `scan_engine=dev-skip`；`CLAMAV_FAIL_CLOSED=false` 时扫描故障降级放行并标 `dev-degraded`；staging/production 启动即拒绝这两种配置。

### 3.1 块编辑与派生版本（K5）

```text
源版本（APPROVED / READY / TEST_PASSED / PUBLISHED）
  → 编辑子块（kb_chunk_edits: draft/submitted，base_hash 乐观锁）
  → 生成派生版本（derivation_type=chunk_edit, parent_version_id=源版本）
  → 超管确认（school.kb.chunk.confirm + 审计）
  → 派生构建（COPY → EMBED(仅改动块) → INDEX → VALIDATE → READY）
  → TESTING → TEST_PASSED → 发布（alias 切流）
```

| 当前 | 事件 | 目标 | 守卫/副作用 |
|---|---|---|---|
| 源版本在线 | 提交块编辑 | 编辑草稿 | 仅子块文本；理由必填；`base_hash` 匹配 |
| 编辑草稿 | 确认并派生 | 派生版本 | 校方超管权限；审计 `kb.version.derived`；复制全部块 |
| 派生版本 | 创建构建 | BUILDING | 跳过解析/切块；仅改动块重嵌（未改块复用向量缓存） |
| 派生版本 | 构建失败 | FAILED | 可重试；源版本与线上 alias 不受影响 |
| 派生版本发布 | alias 切流 | PUBLISHED | 新会话用派生版本；旧会话仍固定源版本 |

---

## 4. 构建任务

```text
QUEUED → PARSING → NORMALIZING → CHUNKING → EMBEDDING → INDEXING → VALIDATING → READY
   │         │           │           │           │           │           │
   └─────────┴───────────┴───────────┴───────────┴───────────┴───────────┴→ FAILED
```

| 阶段 | 进度单位 | 失败处理 |
|---|---|---|
| PARSING | 页/文档 | MinerU 重试；tier 降级；死信 |
| NORMALIZING | 段落/文档 | 记录错误；重试 |
| CHUNKING | 块/文档 | 重试；切块参数错误则失败 |
| EMBEDDING | 批/块 | 重试；超时降级 |
| INDEXING | 批/向量 | 重试；Qdrant 故障 |
| VALIDATING | 检查项 | 失败不可 READY |

**并发/恢复**
- Worker 心跳；超时任务标记 FAILED/STALE。
- 重试创建新 attempt，不覆盖历史。
- 进度事件持久化 `kb_build_events.seq`，支持续传。

---

## 5. 知识库发布/别名

```text
BUILD_READY → TEST_PASSED → PUBLISHED(alias → new collection)
PUBLISHED → ROLLBACK(alias → old collection)
PUBLISHED → OFFLINE
```

- alias：每文档一个 `tenant_{tenant_hash}_kb_d{document_hash}_active`（KB-05 修订，design §7.4 D1-A；`kb_publish_aliases` 行是事实来源）。
- 旧 collection 保留至旧会话结束或 7 天。
- 回滚只切 alias；缓存 Key 含 version。
- 发布/回滚期间零 5xx；旧会话固定 `pinned_kb_version_id`。

---

## 6. 审批

```text
PENDING → APPROVED
        → REJECTED
        → CANCELLED
        → EXPIRED
```

| 事件 | 守卫 | 副作用 |
|---|---|---|
| 提交 | 类型/数据范围/附件 | 创建 steps；给可审批人发 `APPROVAL_TODO` 系统站内信 |
| 通过 | 非提交人（或例外开启+理由） | 执行业务动作；KB/LEAVE 通知提交人 `APPROVAL_APPROVED`；给抄送人发 `APPROVAL_CC_DECIDED`；审计 |
| 驳回 | 理由必填 | KB/LEAVE 通知提交人 `APPROVAL_REJECTED`；给抄送人发 `APPROVAL_CC_DECIDED`；审计 |
| 取消 | 提交人/管理员 | 通知可审批人 `APPROVAL_CANCELLED`；给抄送人发 `APPROVAL_CC_DECIDED`；审计 |
| 超时 | 24h 提醒/48h 升级（阈值按审批类型可配） | 不改状态；给可审批人发 `APPROVAL_TIMEOUT_REMINDER` / 给升级收件人发 `APPROVAL_TIMEOUT_ESCALATED`；步骤 `reminded_at`/`escalated_at` 各最多一次；写审计；不自动通过 |

- 类型注册：KB_DOCUMENT、LEAVE、ACCOUNT_TERMINATION、MCP_SKILLS（二期）、ANNOUNCEMENT（二期）、SKIN（二期）、KB_CUSTOMIZATION（二期）、CREATION（三期）。
- 提交人不能自批；超管例外默认关闭；SaaS 审核员不得审核自己提交学校。
- **M5-APV-05 落地注记（2026-12-21）**：超时扫描不引入 `EXPIRED` 状态，`PENDING → APPROVED/REJECTED/CANCELLED` 状态机不变；`approval_steps.reminded_at/escalated_at` 仅记录阈值通知已发送，CHECK `escalated_at IS NULL OR reminded_at IS NOT NULL`。抄送（`approval_cc_recipients`）只在 PENDING 期间由提交人或该类型审批人整体替换，抄送人不获得审批/撤销权，不改变状态机。升级收件人按内置 `school_super_admin` → `school.role.manage` → `school.approval.todo` 回退，均排除提交人/被处理人；无收件人也落时间戳并写 `notified=false` 审计。ACCOUNT_TERMINATION 的结果通知仍由 termination 域专用模板负责，不重复发。

---

## 7. 请假

```text
DRAFT → PENDING → APPROVED
              → REJECTED
              → WITHDRAWN
```

| 当前 | 事件 | 目标 | 守卫/副作用 |
|---|---|---|---|
| DRAFT | 提交 | PENDING | 校验字段；通知审批人 |
| PENDING | 撤回 | WITHDRAWN | 仅提交人；通知 |
| PENDING | 通过 | APPROVED | 审批权限；通知；审计 |
| PENDING | 拒绝 | REJECTED | 理由必填；通知 |
| APPROVED | 编辑 | — | 拒绝；只读预览 |
| APPROVED | 删除 | — | 拒绝（保留记录） |

- 审批人 = 学生班主任/辅导员（由组织关系确定）；需 B 端审批权限。
- 通过后只读；审批记录含审批人/时间/理由。

---

## 8. 账号删除/撤销登录权限

```text
REQUESTED → PENDING_APPROVAL → APPROVED → RETENTION_READONLY
    │                                    │  ├→ APPEALED → APPROVED/REJECTED
    │                                    │  ├→ FROZEN → RETENTION_READONLY
    │                                    │  └→ ANONYMIZED（到期 worker；DELETED 暂未落）
    │                                    └→ REJECTED（恢复 ACTIVE）
    └→ PENDING_SAAS_REVIEW（唯一活跃超管；本校不生成审批单）
         ├→ 平台通过（saas_approved）→ RETENTION_READONLY
         └→ 平台驳回（saas_rejected）→ REJECTED（用户保持 ACTIVE）
```

| 当前 | 事件 | 目标 | 守卫/副作用 |
|---|---|---|---|
| REQUESTED | 提交审批 | PENDING_APPROVAL | 自助/管理员；通知；目标为唯一活跃超管时改走 `PENDING_SAAS_REVIEW`（不生成 `approval_requests`，审计 `routed_to=saas_review`） |
| REQUESTED | 提交（唯一活跃超管） | PENDING_SAAS_REVIEW | 不生成本校审批单；重复提交 409 `ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS`；管理员发起通知文案为「已提交平台复核」 |
| PENDING_APPROVAL | 通过 | RETENTION_READONLY | 用户状态切换为只读；递增 `token_version` 使现有 access/refresh 失效；允许重新登录但只签发只读会话；所有写接口 403；通知+审计 |
| PENDING_APPROVAL | 拒绝 | REJECTED | 恢复原状态；通知 |
| PENDING_SAAS_REVIEW | 平台通过（`POST /platform/tenants/{tenant_id}/account-terminations/{id}/review`，`decision=approve`，必填理由 1–500 字与 `Idempotency-Key`） | RETENTION_READONLY | 锁申请行；写平台复核六列；事件 `saas_approved`（`actor_id=NULL`）；用户转 `retention_readonly`、`token_version+1`、撤销 refresh 家族；PLATFORM 通道通知+邮件 outbox；平台审计 `platform.account_termination.approved`；提交后 best-effort 清 Redis 会话；到期/申诉/冻结路径与本校通过一致 |
| PENDING_SAAS_REVIEW | 平台驳回（`decision=reject`，必填理由 1–500 字与 `Idempotency-Key`） | REJECTED | 锁申请行；写平台复核六列；事件 `saas_rejected`（`actor_id=NULL`，理由作为 C 端 `reject_reason` 来源）；用户保持 active；PLATFORM 通道通知+邮件 outbox；平台审计 `platform.account_termination.rejected`；可重新提交 |
| PENDING_SAAS_REVIEW | 终局后再次 review / 同键异载荷（含跨租复用同键） | — | 非幂等重放的再次 review 409 `ACCOUNT_TERMINATION_NOT_PENDING`；同键同载荷重放 200 无新副作用（同一复核人 + 同一键 + 同申请 + 同指纹）；同键异载荷或跨租复用同键 409 `IDEMPOTENCY_KEY_REUSED`；均写 `platform.account_termination.review.denied`（同键同载荷重放除外） |
| RETENTION_READONLY | 写操作 | — | 403；审计 |
| RETENTION_READONLY | 申诉 | APPEALED | 通知管理员；倒计时暂停 |
| RETENTION_READONLY | 冻结 | FROZEN | 暂停倒计时；人工复核 |
| FROZEN | 复核恢复 | RETENTION_READONLY | 恢复倒计时/延长 |
| RETENTION_READONLY | 5 天到期（worker `process_account_termination_expiry`，`retention_end_at <= now()`） | ANONYMIZED | 锁申请行+锁用户复核；A5 原地匿名化（`users.status='deleted'`、`token_version+1`、认证附属表清空、档案删除/班级引用置空、会话/消息/反馈/请假/审批直接标识清理）；写 `deletion_proofs` + 对象证据 + `proof_id`/`deletion_scope_json`；事件 `anonymized`（`actor_id=NULL`）、系统审计 `school.account_termination.anonymized`；提交后 best-effort 清 Redis 会话 |
| APPEALED | 维持 | RETENTION_READONLY | 继续倒计时 |
| APPEALED | 撤销 | REJECTED | 恢复 ACTIVE |

**关键语义**
- 审批通过后仍可登录，但只能申诉/只读；所有写操作拒绝。
- 冻结 = 暂停删除倒计时 + 人工复核；不是禁止登录。
- 唯一超管申请：本校不能自批，转 SaaS 平台复核（`PENDING_SAAS_REVIEW`）；本校审批中心不生成审批单/待办，平台通过或驳回均终局，不提供撤回/改判；平台通过后不重查唯一超管身份（更严格复核语义）。
- 保留期内不可提前删除；拒绝恢复原状态。
- 业务数据按 A5 留存矩阵保留/匿名化；删除证明含范围哈希、时间戳、备份到期（`generated_at+180 天`）。
- DEL-05：到期仅处理 `RETENTION_READONLY`；`APPEALED`/`FROZEN` 即使 `retention_end_at` 已过也不处理；重复执行幂等；单申请/单租户失败隔离，事务失败回滚并 best-effort 删刚写证据对象。

---

## 9. 消息/Outbox

```text
Outbox: PENDING → SENDING → SENT
                     ├→ RETRY → SENDING
                     └→ DEAD → 手动重发
```

| 状态 | 说明 |
|---|---|
| PENDING | 待发送 |
| SENDING | 正在发送 |
| SENT | 成功 |
| RETRY | 失败，等待退避重试（最多 3 次） |
| DEAD | 死信，后台可重发 |

- 站内信与邮件独立状态；站内信成功不因邮件失败回滚。
- 平台/租户通道隔离；跨通道记录来源租户。
- B 端已读 MVP；C 端已读二期。

---

## 10. 导入任务

```text
QUEUED → PARSING → VALIDATING → IMPORTING → COMPLETED
                                      └→ PARTIAL / FAILED
```

- 行级错误报告；重复策略（skip/update/reject）配置化。
- 失败可重试；不产生半成品账号（事务/分批提交+回滚策略）。

---

## 11. 幂等与并发不变量

- 所有写操作带 `Idempotency-Key`；唯一约束兜底。
- 审批/请假/删除/发布使用乐观锁或行锁，防止并发非法流转。
- 同一文档版本仅一个活跃构建；同一审批单仅一个最终动作。
- 发布/回滚 alias 切换原子；缓存 Key 含 version。
- 重复工具调用/重复消息不产生重复业务效果。

---

## 12. 审计事件

每个状态流转必须写：
- `actor_id`、`tenant_id`、`action`、`resource_type/id`、`from_status/to_status`、`reason`、`request_id`、`created_at`。
- 敏感值脱敏；审计仅追加、哈希链。
- 非法流转尝试也记录安全事件。

---

## 13. 模型配置版本状态机（M6-SAAS-01A，2026-12-23）

```text
（无记录 / unconfigured）
  └─ PUT 首次（LLM 必填 api_key） ─→ active v1
active vN
  ├─ PUT 修改非密钥字段（沿用当前密文） ─→ superseded vN + active vN+1
  ├─ rotate（新 api_key） ─→ superseded vN + active vN+1
  ├─ rollback（target=任意 superseded vM） ─→ superseded vN + active vN+1（复用 vM 密文）
  └─ revoke ─→ revoked vN（原位更新，版本号不变，保留密文）
revoked vN
  ├─ PUT（重新建立配置；LLM 必须重新提供 api_key） ─→ revoked vN + active vN+1
  └─ rollback（target=任意 superseded vM） ─→ revoked vN + active vN+1（复用 vM 密文）
superseded vM
  └─ 仅可作为 rollback 的目标版本；不能直接变回 active，也不能被 rotate/revoke 选中
```

| 当前 | 事件 | 目标 | 守卫/副作用 |
|---|---|---|---|
| 无记录 | PUT 首次配置 | active v1 | `expected_version=0`；LLM 必填 `api_key`，embedding/rerank 可无 key；同事务写审计 `platform.model_config.updated` |
| active vN | PUT 修改非密钥字段 | superseded vN + active vN+1 | 不得携带 `api_key`（更换密钥必须走 `rotate`）；沿用当前密文/掩码；LLM 必填理由；写审计 `updated` |
| active vN | rotate 轮换密钥 | superseded vN + active vN+1 | 目标必须是当前最新 active 版本；生成新密文/新掩码，旧版本退出运行时使用；写审计 `rotated` |
| active vN | rollback 回滚 | superseded vN + active vN+1 | `target_version` 必须存在且状态为 `superseded`（不能是当前 active 或 `revoked`）；复用目标版本密文/地址/模型名；写审计 `rolled_back` |
| active vN | revoke 撤销 | revoked vN | 仅 active 可撤销；原位更新 `status='revoked'`、`reason`、`created_by`，保留密文与版本号；运行时该模型类型 fail-closed，不回退 `.env`；写审计 `revoked` |
| revoked vN | PUT 重建 | revoked vN + active vN+1 | 版本号继续递增；LLM 必须重新提供 `api_key`；旧 revoked 行保持不可用；写审计 `updated` |
| revoked vN | rollback 回滚 | revoked vN + active vN+1 | 仍只能回滚到 `superseded` 目标（不能把 revoked 版本自身恢复为 active）；写审计 `rolled_back` |
| superseded vM | rotate / revoke | 拒绝 | 最新行不是 active（或目标非最新）→ 409 `MODEL_CONFIG_STATE_CONFLICT` |
| 任意 | 并发写 / 旧版本客户端写 | 拒绝 | 事务级 advisory lock 串行化；`expected_version != 当前最新版本号` → 409 `CONFIG_VERSION_CONFLICT` 并返回最新掩码快照 `detail.current`；数据库 `uq_model_configs_scope_type_version(scope, tenant_id, model_type, version)`（`NULLS NOT DISTINCT`）兜底版本唯一 |

**不变量**
- 同一 `(scope, tenant_id, model_type)` 至多一条 `active`（数据库 partial unique index）；版本行追加后不物理删除（平台/租户均无 DELETE 权限，租户角色仅 SELECT）。
- 版本号单调递增：PUT 修改/rotate/rollback 均 `version = current_latest.version + 1`；`revoke` 不改版本号。
- 修改配置必须填 `reason`；所有写入与审计 `platform.model_config.{updated,rotated,revoked,rolled_back}` 同事务。
- 运行时只读最新行：`active` 生效；`revoked` fail-closed；`superseded` 不会成为当前行；01A 仅启用 global 作用域，租户级覆盖在 01B 接入。
- 响应返回非密钥字段（`provider`/`base_url`/`model_name`/`version`/`status`/`reason`）与掩码/`has_api_key`；审计 metadata 不含 `base_url`；任何响应/日志/审计不含明文 `api_key` 或密文。
