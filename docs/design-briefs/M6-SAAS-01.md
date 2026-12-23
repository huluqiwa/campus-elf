# M6-SAAS-01 平台配置中心与模型密钥管理设计简报

> 对应：`docs/requirements.md` 配置中心（173–177）、`docs/spec.md` §3.13（515–527）、`docs/design.md` §4.1（188–193）、§12（1168–1177）、`docs/milestone.md` §9（SAAS-01）、`docs/test-plan.md` BS-36、`docs/tech-debt.md` TD-113/TD-121/TD-155/TD-160/TD-329。
> 说明：本简报只做设计与待确认项，**不写生产代码**；按 `AGENTS.md` §11，待用户确认 §7 高风险点后再编码。

| 项 | 内容 |
|---|---|
| 日期 | 2026-12-23 |
| 状态 | **用户已确认**（2026-12-23，按 §7 推荐方案执行）；**01A 已完成并合并（PR #235 → squash `e4f5b21`；独立审查首轮 0 Blocker / 2 Major / 7 Minor、复审 0 Blocker / 1 Major / 2 Minor 均不通过 → 修复后再次复审通过 0 Blocker / 0 Major（1 条非阻塞注释 Minor），本地复测核心 65 + 扩展 158 passed，PR CI 与 main push CI 全绿）**；01B 未开始 |
| 关联功能点 | SAAS-01：模型/检索/限流配置；密钥加密/掩码/轮换 |
| 计划分支 | `feature/20261223-m6-saas-01` |
| 验收引用 | `docs/spec.md` §3.13、`docs/design.md` §12、`docs/milestone.md` §9、`docs/test-plan.md` BS-36 |

## 1. 目标与验收

### 1.1 目标（SAAS-01 全量口径）

SAAS-01 分两批交付，**都是 SAAS-01 的组成部分，不改变里程碑编号**；每批一个短分支/短 PR，避免一次改动过大：

- **01A（先做）：配置中心底座 + 模型密钥管理 + 模型配置生效**
  1. 新增模型配置存储（全局，数据模型预留租户字段）：`llm`（对话模型）、`embedding`（嵌入）、`rerank`（重排）三类；每类配置包含 `provider`、`base_url`、`model_name`、加密后的 `api_key`（TEI 类可选）、掩码、版本、状态、操作人与理由。
  2. 密钥加密、掩码、轮换、撤销、版本回滚：
     - API 写入明文密钥后立即加密存储，**任何读接口、日志、审计、异常信息只返回掩码**；
     - 轮换密钥生成新版本并让旧版本退出使用；撤销后该模型类型 fail-closed（不回退到 `.env` 里的旧密钥）；回滚到历史版本生成一个新的生效版本；
     - 管理员每次变更必须填写理由，并写审计（操作人、时间、前后版本/掩码，禁止明文）。
  3. 运行时生效：
     - 数据库里有生效的全局模型配置时优先使用；没有任何数据库记录时保持现状（继续读 `.env` 的 `LLM_*` / `TEI_*`，不破坏现有部署）；
     - 修改后**下一个对话回合 / 下一个构建任务生效，不重启服务**；正在进行中的回合保持旧配置到结束；
     - LLM/嵌入/重排的调用方统一通过解析器取生效配置；测试注入的 `FakeLlm`/`chat_loop` 路径保持不变。
  4. 模型配置平台 API（后端）：列表、创建/修改、轮换密钥、撤销、回滚；读写分别复用已有 `platform.config.view` / `platform.config.edit` 权限，不新增权限码。
  5. 数据库边界：配置表启用 RLS；平台角色可读写，租户角色只读「全局 + 本校」配置、不能写；平台接口写租户覆盖时显式校验目标租户并写目标 `tenant_id` 审计。

- **01B（同属 SAAS-01，随后单独 PR）：切块/检索/限流/配额配置 + 租户级覆盖**
  1. 新增通用配置存储与版本历史（非密钥值），按作用域生效：**租户覆盖 > 全局 > `.env`/默认值**；每次变更生成版本，支持查看历史与回滚。
  2. 首批可配置项（全部有真实运行时消费者，代码静态声明类型/范围/默认值，未知键拒绝读写）：
     - 切块：`kb.chunk_size`、`kb.chunk_overlap_ratio`、`kb.parent_chunk_size`；
     - 检索：`kb.chat_top_k`、`kb.chat_fusion`、`kb.chat_fusion_pool`、`kb.chat_dense_weight`/`kb.chat_sparse_weight`（校验相加为 1）、`kb.ref_min_similarity`；
     - 限流/配额：`limits.chat_turns_per_user_per_minute`（默认 10，对齐 A19）、`limits.tenant_concurrent_streams`（默认 50，对齐 A10）、`quota.daily_requests`、`quota.daily_tokens`（默认 0 = 不限，对齐 A19「不计费、无硬配额」）。
  3. 模型配置的租户级覆盖也在 01B 接入运行时（数据表在 01A 已预留字段）；租户覆盖优先级高于全局。
  4. 运行时接入：KB 构建任务、检索测试/测试沙箱、对话装配按所属租户解析生效配置；对话入口执行每用户轮次限流、租户并发流限制、日请求/Token 配额（Redis 计数，超限返回明确错误，不产生半截流）。

### 1.2 对照验收

- **密钥不回显（SAAS-01 直接验收）**：Given 保存模型密钥，When 查询接口/查看审计/读取应用日志，Then 只出现掩码（如 `****abcd`），不出现明文；数据库列存的是信封密文而非明文。
- **轮换/撤销/回滚**：Given 已有生效版本 v1，When 轮换密钥，Then 生成 v2 且旧密钥不再被运行时使用；When 撤销，Then 该模型类型不再调用任何配置并返回「模型未配置」兜底（不回落 `.env` 旧 key）；When 回滚到 v1，Then 生成新的生效版本且运行时按回滚结果调用。
- **配置变更生效与版本（01B 验收）**：Given 修改全局或租户切块/检索/限流配置，When 下一次构建任务或对话回合开始，Then 使用新值且无需重启；版本号递增，历史可查，回滚后新版本生效。
- **租户隔离**：Given A 校租户连接，When 查询配置表，Then 只能读到全局和 A 校数据，读不到 B 校数据且不能写；When 平台接口指定跨租/不存在租户，Then 404/422 并留拒绝审计。
- **权限与职责**：Given 只有 `platform.config.view` 的平台运营，When 尝试保存/轮换/撤销/回滚，Then 403 且由既有权限守卫写拒绝审计；Given 平台超管，Then 可执行并留成功审计。`platform_auditor` 默认无 `platform.config.view`，与 `docs/rbac-matrix.md` 一致。
- **兼容与迁移**：Given 没有任何配置表记录，When 启动并对话/构建，Then 行为与当前 `.env` 路径完全一致；迁移可 upgrade → downgrade → upgrade，RLS/GRANT/CHECK/唯一索引均有迁移往返测试，`alembic check` 无漂移。
- **与 SAAS-02 的边界**：Given 单平台账号直接改配置，When 未经过第二人确认，Then 在 SAAS-01 中变更仍然生效（仅靠 `platform.config.edit` + 必填理由 + 审计）；**「无第二人确认/审批不能生效，或 break-glass 留痕」这条验收在 SAAS-02 才闭合**，SAAS-01 不宣称关闭 BS-36 全句。

### 1.3 明确不做

- 不新建平台前端应用/页面（仓库当前只有租户管理端 `apps/admin` 与 C 端 `apps/campus`，平台接口先供后续平台前端/运维调用）。
- 不做 SAAS-02 的审批单、双人确认、break-glass、生产特权账号数量检查；不在本点改变 `platform.config.approve` 的用途。
- **不开放 VLM 可写配置与运行时**：当前代码没有 VLM 调用方（`LlmMessage` 明确纯文本），写进去也无法生效，等于假开关；模型类型枚举/表结构可预留 `vlm`，待 VLM 功能立项时再接入并补测试。
- 不做用户级（`user`）配置层；当前需求只要求全局/租户。
- 不做数据库连接配置进后台（继续只读环境变量/密钥管理）。
- 不改变现有 `system_settings` 的布尔开关表与 `GET/PUT /api/v1/platform/settings` 行为；不实现 TD-286（自批例外开关接入）与 TD-155/TD-160 的平台 UI/未知键启动自检。
- 不做 KEK 本身的在线轮换/重加密迁移；本轮「轮换」指外部模型 API Key 轮换。
- 不做计费/精确 Token 账单；日配额只做请求前软硬阈值拦截与用量计数，不生成账单。

## 2. 候选方案与选择

### D1 配置数据承载：新建配置表，保留 `system_settings`（选 A）

- **A（选）**：保留 `system_settings` 只服务现有布尔开关；新建：
  - `model_configs`：模型配置按版本追加（不可变行），字段含 `id`、`scope`（`global`/`tenant`）、`tenant_id`（全局为空，租户覆盖必填）、`model_type`（`llm`/`embedding`/`rerank`，预留 `vlm` 不开放写入）、`provider`、`base_url`、`model_name`、`api_key_enc`（可空）、`api_key_mask`（可空）、`version`、`status`（`active`/`superseded`/`revoked`）、`created_by`（`platform_users.id`，RESTRICT）、`created_at`、`reason`。局部唯一索引保证「同一作用域 + 模型类型最多一条 active」。
  - 01B 新建 `configs`（当前生效值：`id`、`scope`、`tenant_id`、`key`、`value_json`、`version`、`updated_by`、`updated_at`）与 `config_versions`（平台侧历史：`config_id`、`version`、`value_json`、`actor_id`、`reason`、`created_at`，唯一 `(config_id, version)`）。
  - 优点：与 `docs/design.md` §4.1/§12 的模型表、配置中心方向一致；布尔开关与通用配置互不影响；模型版本即行、密钥密文不重复存两份；通用配置历史单表清晰，回滚可审计。
  - 缺点：比单表多几张表与迁移；`model_configs` 版本行会随轮换增长（量很小，可接受）。
- **B 扩展现有 `system_settings` 为通用配置表**：把 `value` 从 32 字符字符串扩成 JSONB，加 `scope`/`tenant_id`/版本。
  - 优点：只维护一套表。
  - 缺点：现有 `system_settings` 有 `value` 长度/布尔默认语义和审批函数直接依赖（`review_registration_request` 里读 `approval.self_exception_enabled`）；改造要同步改数据库函数、RLS（当前租户完全无权限）、既有测试，风险大且容易把现有安全例外开关搞坏；不选。
- **C 配置全部放 `.env` 或进程内 JSON 文件**：
  - 缺点：无法在线改、无版本/审计/租户覆盖，不满足 spec；不选。

### D2 密钥加密与轮换：信封加密 + 不可变版本（选 A）

- **A（选）**：继续使用 `ENCRYPTION_KEK`（`.env` 的 base64 32 字节，绝不入库），但为模型密钥做**信封加密**：
  1. 每条密钥版本生成随机 32 字节 DEK；用 DEK 对 API Key 做 AES-256-GCM；
  2. 由 `ENCRYPTION_KEK` 经 HKDF 域分离（info=`model-config-kek-v1`）得到 KEK 子密钥，用子密钥 AES-256-GCM 包裹 DEK；
  3. 密文封装写入 `api_key_enc`，AAD 绑定 `scope + tenant_id/global + model_type`（不绑定行 id，便于回滚时直接复用历史密文），因此密文不能在不同租户或不同模型类型间移植；
  4. 掩码只存/返回 `****` + 后 4 位（长度不足时只返回 `****`）；解密失败统一抛不含细节的错误；`api_key_enc` 永不出现在任何 API 响应、日志、审计、异常字符串。
  5. 轮换 = 新增版本（新 DEK + 新密文）并把旧 active 置 `superseded`；撤销 = active 置 `revoked`；回滚 = 复制目标历史版本的配置与密文，生成新的 `active` 版本（版本号 +1），不直接复活旧行。
  - 优点：符合 `docs/design.md`「`api_key_enc` 信封加密」措辞；KEK 与业务密钥分层，后续换 KEK 时只需重包 DEK；有审计可追溯，回滚不需要明文。
  - 缺点：多一层加解密与封装格式；需要新增信封加密单元测试（篡改、AAD 错位、DEK 包裹失败）；KEK 轮换流程仍未实现（登记 TD）。
- **B 直接用 KEK 做 AES-GCM（复用现有 `encrypt_secret` 单一层）**：实现更少，但与「信封加密」文档口径不一致，且未来 KEK 轮换要重加密所有密钥；不选。
- **C 接入外部 KMS/Vault 管理模型密钥**：更专业，但当前项目没有 KMS 基础设施与生产部署信息，增加外部依赖和运维复杂度；超出本点，不选。

补充：同一模型类型的非密钥字段（`base_url`、`model_name`）修改也生成新版本（可复用当前密文），同样走理由+审计；首次创建 LLM 必须给 `api_key`，后续改非密钥字段可省略 `api_key` 并沿用当前密文；显式换密钥必须走 `rotate` 接口（避免「普通 PUT 夹带密钥」语义模糊）。

### D3 配置优先级与生效：DB 生效值 > 全局 > `.env` 默认，撤销即停用（选 A）

- **A（选）**：
  - 解析顺序：当前租户生效记录（01B 起）→ 全局生效记录 → 代码默认值（对应现有 Settings 字段，来自 `.env`）。没有任何数据库记录 = 完全沿用现状。
  - **撤销语义**：某作用域最新一条记录状态为 `revoked` 时，解析结果就是「未配置 / fail-closed」，不继续回落到下一层或 `.env`；这样管理员撤销一把曾存在 `.env` 的 key 时，不会意外又用回 `.env` 里的旧 key。
  - 读取方式：运行时每次回合/任务开始用一个轻量查询拿有效配置的 id/version/状态；配置未变则复用进程内缓存（LLM 端口/熔断器保持），配置变化则重建；不依赖进程内 TTL，也不依赖重启，多个 worker 下一次请求即读到新版本。
  - 优点：不破坏现有 `.env` 部署；撤销可预期；即时生效且无缓存漂移；缓存按版本指纹，避免每回合重建熔断器。
  - 缺点：每回合多一次小查询；需要 `ConfigAwareChatOrchestrator` 包装层与缓存回收（详见 D4）；租户覆盖记录多时查询需按唯一索引命中。
- **B 改完等进程 TTL/重启后生效**：实现简单，但不满足「改完生效」且多 worker 行为不一致；不选。
- **C 只写平台 API，运行时仍只读 `.env`**：会形成「界面能改、实际不生效」的假配置；不选。

### D4 运行时接入方式：按租户/配置指纹缓存编排器（选 A）

- **A（选）**：
  - 新增 `ConfigResolver`：入参 `tenant_id` + 所需配置项，通过**租户连接**读取（RLS 自动只看全局 + 本校），解析出不可变快照 `EffectiveConfig`（模型配置、切块/检索参数、限流/配额参数），解密只发生在解析模型密钥进入适配器的瞬间，不进入快照日志。
  - 默认装配（未注入 `chat_loop` 时）用 `ConfigAwareChatOrchestrator` 包装：`run(tenant_id, ...)` 开始先解析当前配置指纹（模型版本/配置版本组合），命中缓存则委托给缓存内的 `ChatOrchestrator`，未命中则用 `build_chat_loop` 等价工厂构建新的编排器并更新缓存（有界 LRU，例如 128 项；被淘汰的 LLM 端口关闭）；每回合保持同一租户/同一配置的熔断器状态直到配置变化。测试注入的 `chat_loop` / `llm_port` 走原路径不变。
  - KB 构建 worker、检索测试/测试沙箱在任务开始时解析一次配置并传给 chunker/embedder/reranker；同一任务中途不切换，避免一份文档混用两套切块参数。
  - `TEIEmbedder`/`TEIReranker` 增加可选 `api_key` 请求头支持（为嵌入/重排密钥预留真实消费点，TEI 无密钥时行为不变）。
  - 生命周期：`main._lifespan` 关机时关闭 `ConfigAwareChatOrchestrator` 缓存里的 LLM 端口。
  - 优点：不改 `LlmPort` 协议与各 Loop 内部逻辑，改动集中在装配层与解析器；配置变化后新回合生效，旧回合不受影响；熔断器按配置版本隔离，避免不同租户密钥互相影响（也自然回应 TD-329 的租户爆炸半径）。
  - 缺点：装配层新增一个包装器与缓存回收；每个回合多一次配置查询；需要新测试覆盖缓存命中/失效/关闭；`provider_name`/`model_name` 的 trace 字段在首次构造时取快照，配置切换后下一回合生效。
- **B 直接改每个 use-site 调用 `get_settings()` 的位置**：分散在 `chat_assembly.py`、`build_task.py`、`retrieval_test.py`、`test_task.py`、`llm.py` 多处，容易漏改，且 LLM 端口在 `create_app` 只建一次无法在线换配置；不选。
- **C 每回合从头构建（不缓存）**：最简单，但每回合丢熔断器状态、重复建立 HTTP 客户端、性能与稳定性都差；不选。

### D5 限流/配额（01B）：Redis 计数，默认不破坏现状（选 A）

- **A（选）**：
  - 复用 `app/auth/revocation.py` 的 Redis 基础设施思路，新增对话级计数器：每用户每分钟轮次（固定窗口/令牌桶二选一，按现有固定窗口风格先实现，后续 TD-121 统一改令牌桶）、租户并发流（进入 SSE 前 `INCR`/退出 `DECR`，带安全 TTL 防泄漏）、租户日请求/Token（按键 + 日期计数）。
  - 默认值沿用已确认口径：每用户 10 轮/分、租户并发 50 流、日配额 0=不限；全部可由全局/租户配置覆盖。
  - Redis 故障时**限流/计数 fail-open 并告警**，不阻塞对话（与现有认证限流口径一致）；超限返回 429/明确业务错误码，不写半截 SSE。
  - 优点：符合 A19/A10 口径；不新增表；配置统一走 `configs`；默认不改变现有限额缺失的部署（只是从无到有启用 A19 已确认的基础限流，会作为高风险点在 §7 明确确认）。
  - 缺点：固定窗口精度与 Redis 故障行为有已知取舍（登记 TD）；日 Token 配额依赖 `llm_usage`/流式 usage 回写，边界可能有一两个请求的延迟（软配额）。
- **B 用数据库 `tenant_quotas`/`usage_logs` 做精确硬配额**：需要新建两张表、事务计数、热点行锁与历史清理，超出「不计费无硬配额」阶段；以后需要计费再迁移；不选。
- **C 只在 Nginx 网关限流**：无法区分租户/用户/模型 token，也不能配置到配置中心；不选（网关限流作为补充，见 TD-076/TD-121）。

### D6 交付切分与 VLM 边界（选 A）

- **A（选）**：SAAS-01 拆成 01A（配置底座 + 模型密钥管理 + 模型生效）与 01B（切块/检索/限流/配额 + 租户模型覆盖）两个短 PR；VLM 仅在枚举/表结构预留，不开放写入。
  - 优点：第一个 PR 就能独立验证「密钥不回显、轮换/撤销/回滚、模型配置生效」；第二个 PR 单独验证「配置版本/租户覆盖/限额」，审查范围清晰，出问题容易回滚；符合「一个子能力一个短 PR」。
  - 缺点：SAAS-01 期间会短暂出现「模型配置能用、检索/限流配置还没上」的中间态，不宣称 SAAS-01 全量完成直到 01B 合并。
- **B 一次 PR 做完全部**：一次交付完整，但迁移+运行时装配+限额并发测试全部堆在一个 PR，审查和定位成本高；不选。
- **C 本轮把 VLM 配置也做成可写**：满足字面上的「LLM/VLM/嵌入/重排」，但当前没有 VLM 调用方，保存后永远不生效，违反「不能有假开关」；不选。若用户坚持要可写，则必须同时明确「仅存储、不生效」并在 UI/API 标注未接入，另登记 TD。

### D7 权限、审计与 SAAS-02 边界（选 A）

- **A（选）**：
  - 复用 `platform.config.view`（读/列表）与 `platform.config.edit`（创建/修改/轮换/撤销/回滚），不新增权限码；默认仍仅 `platform_super_admin` 持有编辑/审批，平台运营默认只读，平台审计无默认权限（与 `docs/rbac-matrix.md` 77–79/170–171 一致）。
  - 所有平台写接口必须：`expected_version` 乐观锁校验（并发修改 409 `CONFIG_VERSION_CONFLICT` 并带最新快照）、`reason` 1–500 字必填、同事务写审计。建议动作名：
    - `platform.model_config.updated` / `.rotated` / `.revoked` / `.rolled_back`；
    - 01B：`platform.config.updated` / `.rolled_back`；
    - 审计 metadata 仅含 `scope`、`tenant_id`、`model_type`/`key`、`version`、前后掩码或前后非密钥值、`reason`；绝不含明文 key/密文。
  - `platform.config.approve` 保持保留，SAAS-02 的变更审批/双人确认/break-glass 基于本点的版本与请求模型追加，不在本点写任何「看起来审批通过」的假流程。
  - 优点：权限最小、无新矩阵改动；审计足以还原「谁在何时改了什么前后值/版本、为什么」；为 SAAS-02 留出干净的挂载点。
  - 缺点：SAAS-01 阶段单账号即可直接生效，需在文档和完成汇报中明确不宣称 BS-36 全句关闭。
- **B 本点顺手加一个简化双人确认**：会与 SAAS-02 的正式审批/break-glass 重复甚至冲突，且需要额外状态机与测试；不选，按 milestone 分工留到 SAAS-02。
- **C 新建配置专用权限码**：现有 `platform.config.view/edit/approve` 已覆盖语义，新增码会造成矩阵与默认角色维护面扩大且无实际收益；不选。

### D8 数据库隔离：新表 FORCE RLS + 双角色最小授权（选 A）

- **A（选）**：
  - `model_configs`、`configs`、`config_versions` 全部启用 `ENABLE/FORCE ROW LEVEL SECURITY`；
  - `campus_elf_platform`：获得读写权限与 `FOR ALL` 策略；平台接口显式校验目标租户存在（写租户覆盖时）并写目标 `tenant_id` 审计；
  - `campus_elf_tenant`：`model_configs` / `configs` 仅 `SELECT`，策略仅允许 `scope='global' OR tenant_id = 当前 tenant_id`；无 INSERT/UPDATE/DELETE 权限；`config_versions` 不授予租户角色（历史只给平台看）；
  - 运行时通过租户连接读取，天然被 RLS 限制在全局 + 本校范围；平台路径只用平台连接。
  - 说明：全局模型密文需要被租户运行时代理解密后调用模型，因此租户角色可 `SELECT` 全局行的 `api_key_enc` 密文；密文由 DEK 加密、DEK 由 KEK 包裹，KEK 只在进程环境变量中，租户角色拿不到明文。这是为支持多租户运行时读取全局配置的必要取舍，测试会锁定「租户角色不能跨租、不能写」。
  - 优点：隔离不靠应用层纪律，迁移测试可验证；不开放租户写，密钥只能平台改。
  - 缺点：需要双角色 RLS 策略与迁移往返测试；全局密文对租户 DB 角色可见（仅密文）。
- **B 所有配置表做成平台表、租户完全无权限，运行时由平台连接读取**：租户请求处理链路里出现平台数据库连接，跨租查询面扩大，安全审查难证；不选。
- **C 配置表不做 RLS，靠应用层过滤**：违反多租户安全红线；不选。

### D9 平台 API 形态（选 A）

- **A（选）**：新增独立 `/api/v1/platform/model-configs` 与 01B 的 `/api/v1/platform/configs`，不复用现有 `/platform/settings` 的布尔接口：
  - 模型配置（全局）：
    - `GET /api/v1/platform/model-configs?model_type=`：返回声明类型、当前生效版本（`provider`/`base_url`/`model_name`/版本/状态/更新时间/理由摘要/掩码/`has_api_key`），不返回密文/明文；
    - `PUT /api/v1/platform/model-configs/{model_type}`：创建/修改非密钥字段（首次 LLM 必须带 `api_key`）；请求体 `{provider, base_url, model_name, api_key?, reason, expected_version}`；`expected_version` 为 0 表示首次创建；
    - `POST /api/v1/platform/model-configs/{model_type}/rotate`：`{api_key, reason, expected_version}`；
    - `POST /api/v1/platform/model-configs/{model_type}/revoke`：`{reason, expected_version}`；
    - `POST /api/v1/platform/model-configs/{model_type}/rollback`：`{target_version, reason, expected_version}`。
  - 01B 新增对应 `/api/v1/platform/tenants/{tenant_id}/model-configs/...` 与 `/api/v1/platform/configs`（全局）、`/api/v1/platform/tenants/{tenant_id}/configs`（租户覆盖，含删除覆盖恢复继承、回滚）；请求体统一带 `reason` 与 `expected_version`。
  - 请求体中的明文 `api_key` 用 `SecretStr`，校验失败响应不回显明文；响应一律 `response_model` 白名单字段，禁止 `api_key_enc` 出现在 OpenAPI 响应模型里。
  - 错误码：未知键/未知模型类型 404；非法值/缺理由/版本冲突分别 422/422/409；权限不足 403（既有守卫）；跨租/不存在租户 404。
  - 优点：与现有 `/platform/settings` 兼容共存；写接口语义清晰（改、轮换、撤销、回滚不混淆）；版本冲突显式，不静默覆盖。
  - 缺点：端点数量较多；平台前端未建前只能通过接口/脚本调用，需要在文档给出调用示例。
- **B 全部复用 `/platform/settings/{key}` 一个端点**：现有响应模型/校验是布尔专用，混入字符串/对象/密钥会让契约和权限审计混合，容易破坏既有测试；不选。
- **C 直接写库/CLI 运维，无 HTTP 入口**：无权限校验/审计/理由强制，不满足 spec；不选。

## 3. 选择结论

采用 **D1-A + D2-A + D3-A + D4-A + D5-A + D6-A + D7-A + D8-A + D9-A**：
1. 新建 `model_configs`（01A）与 `configs`/`config_versions`（01B），保留 `system_settings` 不动；
2. 模型密钥使用 KEK 子密钥信封加密、掩码输出、不可变版本行，轮换/撤销/回滚产生新版本；
3. 配置优先级为租户覆盖 > 全局 > `.env`，无记录保持现状；撤销 fail-closed 不回落 `.env`；
4. 运行时通过租户连接解析配置、按配置指纹缓存编排器，下回合/下任务生效，不重启；测试注入路径不变；
5. 01B 用 Redis 做每用户轮次限流/租户并发流/日请求与 Token 配额，默认值对齐 A19/A10，Redis 故障 fail-open 并告警；
6. VLM 暂不开放可写（避免假开关）；SAAS-01 分 01A/01B 两个短 PR；审批/双人/break-glass 留给 SAAS-02。

**是否需要改 spec/design**：不改变已确认需求；需在实现完成后回写 `docs/design.md` §12 的落地注记（表结构落地、VLM 延后、租户覆盖进入 M6 SAAS-01 01B），并把 `docs/tech-debt.md` 相关条目的处置更新。若用户确认 §7 的选择，则不修改 spec 的验收条款，只在实现记录中注明 BS-36 由 SAAS-01 + SAAS-02 分段闭合。

## 4. 实现顺序（TDD：红 → 绿 → 重构）

### 4.1 01A（先交付）

1. 数据层与迁移：
   - 新增 `app/db/models/config_center.py`（`ModelConfig`）与 `app/db/models/__init__.py` 导出；
   - 新增 Alembic 迁移：建表、CHECK（scope/tenant 组合、model_type/status/version、reason 非空、掩码/密文约束）、外键（`platform_users` RESTRICT、`tenants` RESTRICT）、部分唯一索引（全局 active / 租户 active）、RLS 策略与角色 GRANT；
   - 迁移往返测试（upgrade → downgrade → upgrade、RLS 策略行为、索引/约束、alembic check）。
2. 加密与打码基础：
   - `app/security/encryption.py` 增加 KEK 域分离子密钥、信封加解密、密文格式校验、掩码函数；单测覆盖篡改/AAD 错配/格式非法/明文不出现在 repr/异常；
   - 先写红测（篡改密文必失败、跨租/跨模型 AAD 解密失败、密文复制到不同 scope 失败、掩码规则），再实现。
3. 配置服务与版本状态机：
   - `app/config_center/catalog.py`：模型类型/字段/provider 约束、默认值、掩码与校验统一入口；
   - `app/config_center/model_configs.py`：列出、创建/更新、轮换、撤销、回滚；行锁 + `expected_version` 并发控制；写审计 metadata（无明文）；错误类型与 HTTP 映射；
   - 单测覆盖状态机非法迁移（revoked 不能再 rotate、回滚目标不存在/已撤销、并发版本冲突）。
4. 平台 API：
   - `app/api/platform_configs.py` 新增路由、Pydantic 请求/响应模型（`SecretStr` 入参、响应只含掩码）、复用 `ConfigViewerDep`/`ConfigEditorDep`；
   - 集成测试：无权限 403、理由必填、404/422/409、同事务审计、GET 永不含明文/密文、数据库列存密文。
5. 运行时解析与装配：
   - `app/config_center/resolver.py`：租户连接解析生效模型配置（01A 先支持全局，预留租户来源）、env 兜底、撤销 fail-closed、解密异常处理；
   - `ChatAssemblyFactory` + `ConfigAwareChatOrchestrator`（LRU 缓存、指纹失效、关闭资源）；改造 `main.create_app` 默认装配与 `_lifespan`；保持注入 `llm_port`/`chat_loop` 行为不变；
   - KB 构建、检索测试、测试任务接入有效 embedding/rerank 配置；TEI embedder/reranker 支持可选 Authorization 头；
   - 单测与集成测试：无 DB 配置时与旧行为一致；保存配置后下一回合用新配置；撤销后 fail-closed；轮换后旧 key 不再被调用；并发修改 409。
6. 文档与门禁：
   - 更新 `docs/design.md` §12 落地注记、`docs/test-plan.md` BS-36 部分证据、`docs/tech-debt.md` 处置、`docs/design-briefs/M6-SAAS-01.md` 实现结果；
   - 本地受影响子集 + ruff/mypy/bandit/alembic check；独立代码审查；CI 全绿后再开 PR 合并。

### 4.2 01B（01A 合并后）

1. 新增 `configs`/`config_versions` 模型与迁移（RLS/GRANT/唯一约束/版本历史 FK CASCADE），迁移往返测试。
2. 定义配置目录与校验器（数值范围、枚举、权重和=1、未知键 404）；实现全局/租户覆盖解析与版本历史/回滚（`expected_version` 乐观锁 + 审计）；平台 API 与集成测试。
3. 运行时接入：KB 构建（chunk 参数任务开始快照）、检索测试/测试沙箱、对话装配（top_k/fusion/权重/ref 阈值）、租户级模型覆盖；所有路径断言保存后下一次任务/回合生效、租户间不串配置。
4. 限流/配额：Redis 计数服务（每用户轮次/租户并发流/日请求/日 Token，TTL 与释放路径、fail-open 告警）；接入对话入口与流式结束路径；测试 429/超限/释放/并发（真实 Redis 集成 + 单元时钟注入）。
5. 业务场景测试（BS-36 部分 + 租户隔离/限额链路）、文档回写、独立审查、CI 与 PR 收口。

## 5. 测试策略

| 层级 | 覆盖内容 | 关键断言 |
|---|---|---|
| 单元 | 信封加解密、AAD 绑定、掩码、配置目录校验、版本状态机、解析优先级、缓存指纹、限流计数 | 篡改/错 AAD/跨租解密失败；明文不出现在异常/repr；非法值拒绝；撤销 fail-closed；权重和校验；超限拒绝 |
| 集成（真实 PG/Redis） | 迁移往返、RLS/GRANT、平台 API 权限/理由/乐观锁/审计、审计不含明文、日志捕获不含明文、运行时配置切换、限流并发计数 | 租户连接不能写/不能看别租；平台写租户覆盖写目标 tenant 审计；数据库存密文；旧版本不再调用；并发限流/释放不泄漏 |
| 业务场景 | BS-36 的 SAAS-01 部分：超管保存模型密钥→查询/审计/日志只显示掩码；轮换→运行时用新 key；撤销→fail-closed；回滚→新版本生效；01B 配置修改→下一次构建/对话生效、租户覆盖生效、超限拒绝 | 不仅断言 HTTP 200，还断言数据库状态、版本、审计、运行时实际调用参数/回退话术、Redis 计数与释放 |
| 迁移 | 新迁移 upgrade/downgrade/upgrade、RLS 策略、GRANT、约束、部分唯一索引、`alembic check` | 无漂移；降级不破坏既有数据 |
| 静态门禁 | `ruff`、`mypy --no-incremental`、`bandit app/alembic`、`alembic check` | 全部通过 |
| E2E/前端 | 无平台前端，本点不新增前端 E2E；不影响既有 admin/campus E2E | 现有前端测试回归通过 |
| 明确不宣称 | BS-36 的「无第二人确认不能生效 / break-glass」、VLM 配置、精确计费 | 留到 SAAS-02/VLM 立项/后续 TD |

## 6. 预判技术债（实现回写时登记编号）

1. **VLM 模型配置**：当前无 VLM 调用方，暂不开放可写配置；等 VLM 多模态能力立项时补配置、适配器与测试。
2. **KEK 在线轮换/重加密**：本轮只支持模型 API Key 轮换；KEK 更换需离线重包/重加密流程，登记后续安全硬化。
3. **租户级模型覆盖若 01B 延期**：01A 只开放全局；如用户希望更小步交付，可将 01B 拆出并在 `docs/tech-debt.md` 标注 SAAS-01 未闭环（本简报默认 01B 紧随 01A）。
4. **限流精度与配额边界**：Redis 固定窗口、并发计数异常/TTL 兜底、日 Token 配额按回合结束回写成软配额，存在瞬时一请求窗口；Redis 故障 fail-open；后续按 TD-121/TD-113 统一令牌桶与按租户会话限额。
5. **模型配置与 `fallback_models`**：模型候补链仍沿用 `LLM_FALLBACK_MODELS`/`.env` 配置（不随 DB 模型配置版本化），provider 切换后的候补模型适配留待后续评估；若 per-tenant key 上线，按 TD-329 收紧 4xx 计入熔断的范围。
6. **平台运营 UI 与配置中心体验**：TD-155（`system_settings` 运营界面）、TD-160（未知键启动自检）、平台前端入口仍未做；01A/01B 先交付平台 realm API。
7. **审计拒绝路径细节**：权限不足由既有 `require_permission` 写 `auth.permission.denied`；业务校验失败是否像审批那样额外写拒绝审计，沿用现有平台接口最小口径，后续按平台读/拒绝审计增强（TD-591 同批）统一。
8. **`system_settings` 与 `configs` 两套配置入口**：现有布尔开关短期保留旧入口；待平台前端落地时评估是否统一导航/目录，避免运营人员找不到入口。

## 7. 高风险确认（按 AGENTS §11，需用户确认后才能编码）

以下 6 条是本点涉及加密、权限、租户隔离、运行时切换与验收边界的决策。**建议全部按推荐执行**；请直接回复「确认」，或指出某条要改。

1. **分批交付**：SAAS-01 拆成 01A（配置中心底座 + 模型密钥加密/掩码/轮换/撤销/回滚 + 全局模型配置生效）和 01B（切块/检索/限流/配额 + 租户覆盖），两个短 PR 先后交付；01B 合并前不宣称 SAAS-01 全量完成。是否同意？
2. **VLM 暂不开放**：当前没有 VLM 调用方，先保留模型类型枚举/表结构，不提供可写入口，避免「保存了却永远不生效」的假配置；等 VLM 功能立项再接。是否同意？
3. **密钥与撤销语义**：模型 API Key 采用信封加密（随机 DEK + KEK 子密钥包裹，AES-256-GCM，AAD 绑定范围/模型类型）；旧版本密文保留用于审计/回滚，轮换后旧密钥不再使用；**撤销后该模型类型 fail-closed，不回退到 `.env` 的密钥**；所有接口/日志/审计只显示掩码。是否同意？
4. **优先级与生效**：数据库生效配置优先于 `.env`，没有任何数据库记录时保持现在 `.env` 的行为；修改后下一次对话回合/下一个构建任务生效，无需重启；租户覆盖优先于全局（01B 接入）；测试注入的 fake 路径不变。是否同意？
5. **权限与审批边界**：复用 `platform.config.view` / `platform.config.edit`（默认只有平台超管能改，运营只读，平台审计无默认权限），所有变更必须填理由并写审计，不新增权限码；**本点不做 SAAS-02 的审批/双人确认/break-glass**，所以「无第二人确认不能生效」在 SAAS-02 才关闭；本点不建平台前端页面。是否同意？
6. **限流默认值（01B）**：按已确认的 A19/A10 启用默认值——每用户 10 轮/分钟、租户并发 50 流、日请求/Token 配额默认 0（不限）；Redis 故障时 fail-open 并告警。是否同意这套默认值？（如果你希望先默认不限流、只保留可配置能力，也可以改成默认关闭。）

## 8. 实现结果

### 8.1 本次范围与状态（2026-12-23）

- 已按 §7 推荐方案实施 **01A（配置中心底座 + 模型密钥管理 + 全局模型配置运行时生效）**；01B（切块/检索/限流/配额与租户级覆盖）尚未开始，**SAAS-01 未全量完成**。
- 分支 `feature/20261223-m6-saas-01`；迁移 revision `f1a3c5e7b9d1`（`down_revision=e7b2c4d6f8a0`）。
- 本地门禁已通过并已合并 PR #235（squash `e4f5b21`）；首轮独立审查不通过（0 Blocker / 2 Major / 7 Minor），复审不通过（0 Blocker / 1 Major / 2 Minor），再次修复后复审通过（0 Blocker / 0 Major，1 条非阻塞注释 Minor），修复与复测记录见 `docs/review-log.md`；PR CI 与 main push CI 全绿，分支已删。

### 8.2 文件清单

- 数据层：新增 `backend/app/db/models/config_center.py`（`ModelConfig`，表 `model_configs`），`backend/app/db/models/__init__.py` 导出；新增迁移 `backend/alembic/versions/f1a3c5e7b9d1_m6_saas01a_model_configs.py`（CHECK 约束、active partial unique index、RLS `platform_scope`/`tenant_read`、租户仅 SELECT、平台 SELECT/INSERT/UPDATE 不授 DELETE）。
- 加密：`backend/app/security/encryption.py` 新增模型密钥信封加密/解密/掩码与 KEK 子密钥（`env1.<wrap_nonce>.<wrapped_dek>.<value_nonce>.<ciphertext>`，两层 AES-256-GCM，AAD 仅绑定 scope/tenant_id/global/model_type）。
- 配置中心：新增 `backend/app/config_center/{__init__.py,catalog.py,errors.py,model_configs.py,runtime.py}`；可写类型 `llm(openai_compat)`、`embedding(tei)`、`rerank(tei)`，`vlm` 保留但不可写（TD-595）。
- 平台 API：新增 `backend/app/api/platform_configs.py` 并在 `backend/app/main.py` 注册：
  - `GET /api/v1/platform/model-configs?model_type=`（`platform.config.view`）
  - `PUT /api/v1/platform/model-configs/{model_type}`、`POST .../rotate`、`POST .../revoke`、`POST .../rollback`（`platform.config.edit`）
  - 写操作必须带理由，与 `append_audit` 同事务；审计动作 `platform.model_config.{updated,rotated,revoked,rolled_back}`，只记录版本/状态/掩码/reason，不含明文、密文或 `base_url`；响应返回非密钥字段（`provider`/`base_url`/`model_name`/`version`/`status`/`reason`）与掩码/`has_api_key`，任何响应/日志/审计不含明文 key 或密文；版本冲突 409 附带最新掩码快照（含非密钥字段）。
- 运行时/适配器：`backend/app/config.py` 增加 `tei_embed_api_key`/`tei_rerank_api_key`；`backend/app/kb/{embedding.py,rerank.py}` 支持可选 Bearer key 与 `DisabledEmbedder`/`DisabledReranker`；`backend/app/harness/chat_assembly.py` 空 embedding URL 使用 Disabled；新增 `backend/app/harness/config_aware.py`（`ConfigAwareChatOrchestrator`，按 `(tenant_id, meta_fingerprint)` LRU 缓存、配置/吊销/回滚下一回合生效、DB 读取异常 fail-closed、显式注入 `llm_port`/`chat_loop` 保持静态路径）；`backend/app/kb/{build_task.py,test_task.py,retrieval_test.py}` 接入按租户解析有效配置。
- 测试：新增 `backend/tests/test_config_center_encryption.py`、`test_config_center_runtime.py`、`test_model_config_adapters.py`、`backend/tests/harness/test_config_aware.py`、`backend/tests/integration/test_platform_model_configs_api.py`、`backend/tests/integration/test_migration_saas01a_roundtrip.py`；调整 `backend/tests/support/db.py`（清理 `model_configs`）与 `backend/tests/integration/test_rls_policy_coverage.py`（列为平台表）。

### 8.3 本地验证证据（2026-12-23）

- 核心：`pytest -q` 跑 8 个文件（新增 6 + `test_rls_policy_coverage.py` + `test_platform_settings_api.py`）→ **65 passed**（含修复后补充：ConfigAware 流式在用端口延迟关闭/旧指纹回收/`persist` 透传、旧快照不覆盖新条目/缓存命中保留 DB effective settings/关闭取消可重试/淘汰跳过在用条目、KB 三入口按租户捕获 Settings、日志无明文密文 `caplog`、指纹含 `api_key_mask`、版本唯一约束迁移断言）。
- 受影响扩展：13 个单元/集成/业务场景文件 → **158 passed**（含 `test_config.py`、`test_security_encryption.py`、`test_app_llm_assembly.py`、`test_chat_assembly.py`、`test_kb_embedding_unit.py`、`test_kb_rerank_unit.py`、`test_kb_retrieval_test_unit.py`、`test_kb_retrieval_test.py`、`test_kb_build_worker.py`、`test_campus_chat_rbac.py`、`test_bs_m3_03_kb_build.py`、`test_bs_m3_07_retrieval_test.py`、`test_bs_m4_01_chat_fast_path.py`）。
- 静态：`ruff check app tests scripts alembic` 通过；`mypy --no-incremental app tests` 435 文件通过；`mypy --no-incremental --explicit-package-bases scripts` 6 文件通过；`bandit -q -r app -x tests` 通过（仅既有 nosec 警告）；`alembic -x db_url="$TEST_DATABASE_URL" check` 输出 `No new upgrade operations detected`（仅既有循环 FK SAWarning）。
- 迁移往返：`test_migration_saas01a_roundtrip.py` 验证临时库 upgrade -> 表/列/约束/索引/RLS/权限（平台 DELETE 为 false）-> downgrade 到 `e7b2c4d6f8a0` -> 再 upgrade -> `alembic check`。

### 8.4 与简报的差异 / 实现取舍

1. 密钥信封 AAD 只绑定 `scope/tenant_id/global/model_type`，不绑定版本与 config id，以便回滚复用旧版本密文；版本/状态由数据库约束与审计保证。
2. `revoke` 不新增版本，原位把 `status` 置 `revoked` 并更新该行 `reason`/`created_by`（保留 `created_at` 与密文）；原创建人/理由由审计前后快照可追溯（TD-598）。
3. 审计 metadata 不含 `base_url`（防止内网地址进入审计文本），只保留模型类型、版本、状态与掩码；满足「禁止明文/密文」。
4. 平台连接不授予 `DELETE`（比简报「读写」更收紧），版本历史与历史密文不能经平台连接删除。
5. `revoked` 后该模型类型 fail-closed：LLM 无可用端口返回原有未配置错误，embedding/rerank 使用 Disabled 端口返回 `EMBED_MODEL_UNAVAILABLE`/`RERANK_MODEL_UNAVAILABLE`；不会回退到 `.env` 的对应密钥。`ConfigAwareChatOrchestrator` 读取配置 DB 异常时也 fail-closed 停用全部模型，不回落 `.env`。
6. 回滚目标仅允许 `superseded` 版本，生成新的 `active` 版本（version+1）；`revoked` 版本不可回滚，避免把已撤销密钥重新启用。
7. 409 版本冲突已按 D7 返回最新掩码快照（`detail.current`），客户端可直接对齐版本。
8. 响应契约口径（2026-12-23 独立审查 M2 后用户确认“要显示”）：API 响应与 409 `detail.current` 保留非密钥字段 `provider`/`base_url`/`model_name`/`version`/`status`/`reason` 及掩码/`has_api_key`；审计 metadata 仍不含 `base_url`；任何响应/日志/审计均不得出现明文 `api_key` 或 `api_key_enc` 密文。文档与测试统一按此口径，不再声称响应不含 `base_url`。
9. 模型配置版本唯一性由数据库唯一约束 `uq_model_configs_scope_type_version`（`scope, tenant_id, model_type, version`，`NULLS NOT DISTINCT`）兜底，应用层 advisory lock + `expected_version` 乐观锁仅作并发控制；`ConfigAwareChatOrchestrator` 缓存指纹纳入 `api_key_mask`，且旧指纹条目在流式回合结束后回收（不再只等 LRU 淘汰）。

### 8.5 新增/关联技术债

- TD-595：VLM 暂不开放可写入口与运行时接入（已延后，VLM 功能立项时）。
- TD-596：KEK 在线轮换与存量模型密钥重加密/rewrap 工具未实现（已延后，生产密钥轮换/KMS 接入前）。
- TD-597：模型配置主模型/DB 覆盖与 `LLM_FALLBACK_MODELS` 候补链共存、provider 切换适配及 per-tenant key 熔断口径（沿用 TD-329，已延后）。
- TD-598：`revoke` 原位更新导致该行原始创建理由/创建人被撤销理由/操作人覆盖，逐版本不可变元数据待补（已延后，若审计要求独立保留创建元数据时加列或事件表）。
- TD-599：`base_url` 当前允许 `http://` 及任意主机/回环地址，生产前需约束为 https 或显式内网白名单并禁止回环/元数据地址（已延后，生产上线前/安全硬化批次）。