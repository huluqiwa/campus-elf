# 校园陪伴精灵 — 里程碑计划（milestone.md）

| 项 | 内容 |
|---|---|
| 版本 | v1.0 |
| 日期 | 2026-10-19 |
| 状态 | 待用户确认；确认前不进入 M0 |
| 上游 | `docs/spec.md`、`docs/design.md` |
| 规则 | 严格按 M0→M6 顺序逐功能点开发；一个功能点完成后汇报，不并行铺开 |

---

## 1. 里程碑原则

1. **纵向切片**：每个里程碑交付可运行、可验收的闭环，不按“先写完所有表再写所有接口”铺开。
2. **依赖优先**：后续里程碑只依赖前序里程碑已验收能力；跨里程碑依赖必须显式列出。
3. **一次一个功能点**：每个功能点走“数据→接口→前端→测试→审查→修复→复测→复审→提交”。
4. **门禁统一**：所有功能点必须通过单元/集成/业务场景测试 + 代码审查；AI 功能加评估；涉及性能的里程碑加压测。
5. **不提前实现二期/三期**：只预留扩展点，不写 UI 与业务逻辑。
6. **Spec 变更**：实现中发现矛盾，先更新 spec/design 并经确认；不得静默改范围。

---

## 2. 里程碑总览

| 里程碑 | 主题 | 目标 | 主要功能点 |
|---|---|---|---|
| M0 | 基座与兼容性 | 一键启动、依赖验证、Harness/测试骨架 | SYS-01、OBS-01、测试基础设施、MinerU 4.0.12/Langfuse 4.63.0+SDK 5.0.2/Arq 验证 |
| M1 | 租户与身份 | 学校能注册、平台能审核、三端能登录、权限隔离 | TEN-01～03、AUTH-01～05、RBAC-01～03、AUD-01 基座 |
| M2 | 组织与人员 | 校方导入人员、配权限、敏感字段合规 | ORG-01～06 |
| M3 | 知识库闭环 | 上传→审批→构建→测试→发布→分块预览（含文档人群 ACL、块编辑） | KB-01～10、APV-02、OBS-02/03（可选） |
| M4 | AI 与 C 端 | 流式问答、引用、思考摘要、反馈、多意图（含人群过滤） | AI-01～10、DASH-02 采集侧 |
| M5 | 审批/请假/消息/删除 | 校务闭环与 5 天状态机 | APV-01/03/04/05、LEAVE-01/02、MSG-01～05、DEL-01～05 |
| M6 | SaaS 运营与硬化 | 平台配置、看板、审计、备份、压测、部署 | SAAS-01～05、DASH-01/02、NFR-01～04、OBS-02 生产 |

> 说明：M3 的 KB 审批先使用通用审批引擎的最小实现（APV-01 基座），M5 再扩展请假/删除类型；避免 M3 与 M5 重复造审批。

---

## 3. M0 — 基座与兼容性

### 3.1 目标

建立可运行、可测试、可观测的工程基座；验证 Python 3.13、MinerU 4.0.12、Arq、Qdrant、Langfuse optional 等关键依赖。

### 3.2 范围

- 仓库初始化：先 `.gitignore` 再 `git init`；`.env.example`、README、AGENTS.md。
- Docker Compose core：PostgreSQL 16、Redis 7.4、MinIO、MailHog、ClamAV。
- Qdrant、MinerU 4.0.12（GPU，`mineru[torch]`）、TEI CPU（嵌入/重排）。
- FastAPI 主服务骨架、Arq Worker 骨架、健康检查、配置、结构化日志、统一错误码、request_id。
- Harness contracts/trace/audit/prompt 注册表空壳；空壳 Loop 能发 SSE 并记录 stop_reason。
- admin/campus 前端脚手架（Vite + Element Plus / Vant 4）。
- 测试基础设施：pytest、httpx、Playwright、测试数据库/Redis/MinIO/Qdrant、测试数据清理。
- Langfuse **Server 4.63.0 + Python SDK 5.0.2** optional profile（默认关闭）；本地 trace 表/JSONL；验证 OTel 接入与 v4 read API。
- 依赖兼容性验证：FastAPI/SQLAlchemy/asyncpg/greenlet/Alembic/LangGraph/Ragas/Arq。
- CPU 嵌入/重排基准；MinerU 6GB 显存 Standard/Basic/Flash 降级验证。

### 3.3 退出标准

- `docker compose up` 一键启动 core；健康检查通过。
- MinerU V1 API `/v1/health` 通过；PDF 在 6GB 下跑通 Standard（M0-E 实测：三档均可用、显存 <500MiB、未触发降级；Standard→Basic→Flash 降级链由 M3 执行器实现并验证）。
- 空壳 Loop 发 `meta/step/done` SSE，记录 stop_reason。
- 本地 trace 必发；Langfuse 关闭不影响运行，开启后映射正确（mock 端点）。
- Python 3.13 下核心依赖可导入/启动；不兼容项已报告，不静默替换。
- 前端 admin/campus 可启动；Playwright 可跑通一个空页面。
- 业务场景测试骨架跑通一条示例链路（如“健康检查→trace”）。

### 3.4 风险

| 风险 | 应对 |
|---|---|
| Docker 引擎未启动 | 启动 Docker Desktop/WSL2；验证 11GB/16CPU/4GB swap |
| Arq 不支持 3.13 | M0 验证；不兼容则提出 Taskiq 等替代，等确认 |
| MinerU 6GB OOM | Standard→Basic→Flash；记录降级率；必要时默认 Basic |
| Langfuse 组件重 | 默认 optional；生产独立主机；Server 4.63.0 固定、不跟 latest |
| 16GB 内存不足 | 资源限额；按需 profile；不启 Langfuse |

### 3.5 DoD

基座可一键启动、依赖验证报告、测试基础设施可用、空壳 Loop 可观测、文档同步、原子提交。

---

## 4. M1 — 租户与身份

### 4.1 目标

学校能注册、平台能审核开通、三端能登录、RBAC+数据范围生效、审计基座可用。

### 4.2 范围

- TEN-01 学校注册/资质提交。
- TEN-02 SaaS 审核/开通/学校编号/超管账号/邮件。
- TEN-03 生产放行开关关闭；开发跳过开关默认 false。
- AUTH-01 三端登录；AUTH-02 JWT/Refresh 轮换/撤销；AUTH-03 密码策略/历史/重置；AUTH-04 MFA 可选；AUTH-05 失败锁定；AUTH-06 会话设备管理（限量 + 退出其它设备，A31）。M1-D 拆为 D1（AUTH-03/05，含员工/平台邮件重置）与 D2（AUTH-04 MFA）；学生校管重置在 M2 交付（依赖 M1-E 权限矩阵）。
- RBAC-01 角色/权限矩阵；RBAC-02 数据范围；RBAC-03 审批职责分离基础。
- AUD-01 审计基座（哈希链、仅追加）。
- 租户中间件 + RLS + 仓储过滤（**M1-A 已落地**：三连接/双应用角色、策略按角色限定、复合外键、覆盖度门禁）。
- M1-A 遗留项锚点：TD-066/073（dev/prod 登录角色与启动自检，M1-B）、TD-067（refresh token 清理任务，M1-C）、TD-074（realm 与连接类型断言，M1-C）、TD-072（平台跨租通道，M1-E）、TD-068（审计链校验，M1-F）。

### 4.3 依赖

M0 完成；PostgreSQL/Redis/MailHog 可用；`docs/rbac-matrix.md` 初版确认。

### 4.4 退出标准

- 学校注册→SaaS 审核→学校编号/超管账号/邮件→首登改密业务场景通过。
- 三端登录；首次登录强制改密；错误/锁定/token 轮换/撤销测试通过。
- 教师/学生跨班级、跨租访问被拒绝；RLS 生效。
- 权限矩阵初版；审批自批被拒绝；超管例外默认关闭。
- 生产环境跳过审核开关无法开启；审计记录可查、哈希链校验通过。
- 会话设备管理：超限登录踢最久未用设备（被踢方下一请求 401）；设备列表/下线/退出其它设备可用且审计留痕。
- 业务场景测试覆盖注册/审核/登录/权限/跨租；代码审查通过。

### 4.5 风险

- 邮件服务未配置：开发用 MailHog；生产 SMTP 待提供。
- 单平台管理员双人确认：M1 只记录策略；M6 配置中心实现 break-glass。
- RLS 与连接池：需验证 `SET LOCAL` 事务上下文；测试覆盖。

---

## 5. M2 — 组织与人员

### 5.1 目标

校方可以维护教师/学生/班级/课程/关系，批量导入可用，敏感字段合规。

### 5.2 范围

- ORG-01 教师/学生档案（含年龄/性别/职位/任教班级/课程/班主任/辅导员）。
- ORG-02 手动录入 + CSV/XLSX 异步导入、错误行报告、重复策略、失败重试。
- ORG-03 班级/课程/教师任职/班主任/辅导员关系。
- ORG-04 身份证可选采集、AES-GCM+HMAC、前 3 后 4、权限+理由+审计。
- ORG-05 部门/科室树（`departments`）与教师部门归属；部门/归属纳入导入与错误行报告（A30，供 KB-09 人群选择器）。
- ORG-06 入学年份与学年流转（2026-10-25 用户确认）：入学年份=班级届身份（唯一键成分、不可改）、当前年级可流转刷新；学年流转（批量刷新+毕业班级归档+幂等键+dry_run）；学生账号本点不动。B 端页面前落地。
- 权限账号/多角色；可选 HTTP 人员核查适配器（默认关闭）。
  - **M2-UI3 批次登记**（简报 `docs/design-briefs/M2-UI3-custom-roles-accounts.md`；一个功能点一个 PR）：
    187a 库层不变量与自扩权守卫、187b 自定义角色创建/删除、187c 角色级数据范围编辑、187d 用户↔多角色绑定、
    187e 权限账号停用/启用（前五批已完成并过 CI）；
    **187f-A 测试与门禁补全**（只改测试与门禁，不动生产行为）——**已交付（PR #14 → 合并提交 `dbec369`）**：
    **T1** TD-221 定位并消除 `app/auth` 分支覆盖率读数的非确定性（摇摆源为 `service.py` 的 `2046 → 2047` 弧，
    已补确定性用例独占；PR 与合并后 main 两次 run 读数**同为 410/504 = 81.35%**，门槛 80% 过；**目标 82 未达标**
    ——需 414 条分支、现 410，还差 4 条；**2026-10-30 后续已达成**：PR #25 补 5 条逐弧用例后读数 417/506 = 82.41%，
    门槛由 PR #26 抬到 82，回滚＝改回 80，上面的 410/504 是 187f-A 交付时点读数）；**T2** TD-205② 补「同角色权限 PUT 与范围 PUT 用同一
    `version` 并发 → 恰好一个成功、`roles.version` 只 +1、409 的 `latest` 带赢家新值」；**T3** TD-228 其余测试
    文件的审计/会话查询按用例租户收窄 + 并发用例补任务取消兜底；**T4** TD-229 迁移目录纳入 ruff 门禁（先清零
    3 条存量）；**T5** TD-230 MFA 侧补「别租 id 不得排进对方账号锁队列」同形用例；
    **187f-B 审计字段收口**——验收编号 **T6** TD-231 `sessions_revoked` 三处口径与「布尔 vs 条数」类型分叉统一
    （动 `mfa_admin.py`/`platform_admin.py`/`auth/service.py` 与两条已交付链路的既有用例）——**已交付**（PR #16 →
    合并提交 `0ffdb2d`，2026-10-29）：
    整数键 `sessions_revoked` **全仓只写整数**，含义统一为「本次真正断开的**活跃**会话家族数」
    （未撤销且未过期，与设备列表取数一致），四个写它的动作（停用 `school.user.deactivated` /
    租户 MFA 重置 `school.user.mfa_reset` / 平台 MFA 重置 `platform.user.mfa_reset` /
    密码重置 `auth.password.reset`）口径一致；自助链路的布尔语义改用新键 `sessions_all_revoked`，
    `sessions_revoked_count` 并入同名整数键后消失；两条 MFA 重置链路各补一条「过期家族不计入」用例，
    密码重置补一条计数 + 键名用例；`design.md` §5.12 改成「口径一致 + 键名对照表」；
    187g 前端角色页与权限账号页（含 TD-198 `name` 非空白、TD-200 `resettable` 下发）。
- B 端人员管理页面。

### 5.3 依赖

M1 的身份/RBAC；租户上下文。

### 5.4 退出标准

- 手动/批量导入业务场景；重复/错误行报告正确；失败可重试。
- 身份证加密存储、默认掩码、完整查看权限+理由+审计。
- 数据范围正确：教师只看所任课班级/本人；班主任/辅导员范围正确。
- 删除权限账号后无法登录、token 失效、审计写入。
- M2-UI3 测试与门禁补全 T1–T5 逐项有「改前红 / 改后绿」证据或写明不适用理由；覆盖率类验收只认 CI 产物
  `coverage.json` 的读数，不认本地数字（简报 §16）。**T1–T5 已于 2026-10-29 随 PR #14 交付**（交付时点读数
  `app/auth` 410/504 = 81.35%）；**T1 的目标随后达成**：PR #25 补 5 条逐弧用例后，CI run `41078941427`
  与门槛 PR #26 run `41086807009` 均为 **417/506 = 82.41%**，`THRESHOLDS["app/auth"]` 由 80 抬到 82，回滚＝改回 80。
  T6（TD-231）在
  187f-B 单独收口——**已交付**（PR #16 → 合并提交 `0ffdb2d`，2026-10-29）：整数键 `sessions_revoked` 只写「断了几台活跃会话」、布尔语义改键
  `sessions_all_revoked`、`sessions_revoked_count` 消失；口径与键名的对照表以 `docs/design.md` §5.12 为准。
  T3 的两条边界
  （「精确条数」按租户收窄、「必须为空」保留全表口径；`test_campus_chat_rbac.py` 判定不适用并写明理由）
  以简报 §16.1 的表格为准。
- 部门树层级正确；教师调岗后审计含变更前后值，人群判定按新部门生效（缓存失效）。
- M2 边界评审须对 **TD-264**（本地与 CI 的解释器补丁版本是否钉版）给出处置；`app/auth` 分支覆盖率「抬到 82%」的验收只认 CI 产物（本地 417/506 = 82.41%；PR #25 CI run `41078941427` 与合并后 main run `41082150650` 读数均为 417/506 = 82.41%；`THRESHOLDS["app/auth"]` 随之抬到 82（第 2 次读数＝门槛 PR #26 backend run `41086807009`：834 passed、417/506 = 82.41%），回滚＝改回 80）。
- 业务场景测试+代码审查通过。

### 5.5 风险

- 导入文件格式/编码差异：提供模板、行级错误、编码检测。
- 身份证可选与业务核验冲突：按确认的可选策略；完整查看受控。
- 关系数据错误导致请假审批人选错：导入后校验班主任/辅导员存在。

### 5.6 M2 边界评审记录（2026-10-31）

依据 AGENTS §10.3 与本节退出标准，本轮把 **M2 期间登记（来源列含 M2）的 78 条台账条目**逐条过完；每条的状态、去向与
证据以 `docs/tech-debt.md` 为准，下表是按处置归类的索引（同一条目只出现一次；TD-258 跨两档，见对应条目注明）：

- **已完成（M2 交付，28 条）**：TD-174、TD-181、TD-183、TD-187、TD-192、TD-194、TD-197、TD-198、TD-199、TD-200、
  TD-202、TD-205、TD-223、TD-227、TD-228、TD-229、TD-230、TD-231、TD-234、TD-242、TD-243、TD-244、TD-246、
  TD-252、TD-254、TD-262、TD-263、TD-264。
- **已完成（跨期条目本轮复核，5 条，不计入上述 78 条）**：TD-069、TD-070、TD-141、TD-152、TD-172（来源早于 M2，本轮确认已交付）。
- **已完成（M2 台账条目，M3 提前收口，3 条，计入 78 条）**：TD-259、TD-260、TD-261（2026-10-31，PR #33 → 合并提交 `75c8a08`）。
- **已拒绝（3 条）**：TD-182（不加二次确认接口，dry_run 预览 + 审计为最终防线）、TD-204、TD-267。
- **已采纳 → M3（7 条 + TD-258）**：TD-195、TD-226、TD-232、TD-245、TD-251、TD-253、TD-265；
  TD-258 的「本点新增代码」部分已随 187g-C 交付，其余既有页面同形问题按 M3 清理。
- **2026-10-31 更新**：TD-259/260/261 的完成事实见上方「已完成（M2 台账条目，M3 提前收口）」；「已采纳 → M3」档剩余条目与 TD-258 的既有页面部分尚未开始，下方「已延后 → M3」17 条按原去向。
- **已延后 → M3（17 条）**：TD-184、TD-193、TD-203、TD-233、TD-235、TD-237、TD-238、TD-239、TD-240、TD-241、
  TD-247、TD-248、TD-249、TD-250、TD-255、TD-256、TD-257；其中 TD-233 的落点写死为「M3 首个动那 4 个测试文件的
  后端点」，TD-240/241/247～250 与 TD-226 的 API 契约统一同批。
- **已采纳 → M6（7 条）**：TD-175、TD-176、TD-177、TD-180、TD-189、TD-191、TD-224。
- **已延后 → M6（11 条）**：TD-179、TD-185、TD-186、TD-188、TD-196、TD-201、TD-225、TD-266、TD-268、TD-269、TD-270。
- **已延后 → M5/M6（1 条）**：TD-178。
- **跨期条目去向维持**：TD-136、TD-144（已采纳 → M3）；TD-123（已延后 → M4）；TD-129、TD-134、TD-139、TD-142、
  TD-146、TD-155、TD-157、TD-158、TD-160、TD-161、TD-166、TD-168、TD-169（M6；其中 TD-139 为已采纳，其余已延后）。

四项口径整改的落点：TD-254（Playwright 配置加载时校 `dist` 新鲜度，两个配置共用 `e2e/helpers/dist-freshness.ts`）、
TD-262（文档只抄脚本输出的 `percent` / `covered/total` / 门槛，不再手算目标缺口）、
TD-263（`.gitattributes` 加 `* text=auto eol=lf`）、TD-264（backend CI 固定打印 `python -VV` 与 coverage 版本；首次打印已由 PR #29 backend run `41139124064` 验证：`Python 3.13.18`、`Coverage.py 7.17.0`）。

验收证据核对：M2-UI3 T1–T5 的改前红/改后绿证据在 `docs/review-log.md` 187f-A 段（T2 为新增即绿，已在简报写明），T6 在 187f-B 段；
`app/auth` 82.41% 取自 CI 产物（门槛验收两次读数：PR #25 run `41078941427`、PR #26 run `41086807009`；PR #29 与合并后 main 亦为 417/506，见下）；
TD-183/192 全栈 E2E 18 例全绿（2026-10-31，PR #27 → 合并提交 `a928645`）；
TD-254 前检正反两向实测（缺 `dist` / 源码较新 / 删除源码 → 中止；重建、只改单测文件或只改生成的 d.ts → 放行）、mock E2E **96 passed（2.3m）**。

交付事实（合并后回填，2026-10-31）：PR #29 触发的三套 CI 全绿（`evals` 按路径过滤未触发）——backend run `41139124064` **834 passed / 827.59s**
（版本 `Python 3.13.18`、`Coverage.py 7.17.0`；`app/auth` 82.41%＝417/506、门槛 82 PASS）、
frontend/e2e run `41139124170`（单测 67+96、Playwright **96 passed / 2.1m**）、security run `41139124119` success；
PR 经 **rebase 合并**为 `1312523`（2026-10-30T23:29:56Z，UTC；北京时间 2026-10-31 07:29:56），分支已删除。合并后 main 推送 CI 同批全绿（同样只有 backend/frontend/security 触发）：
backend run `41144815937` **834 passed / 755.81s（12:35）**（四包读数与 PR run 逐包一致，`app/auth` 82.41%＝417/506 PASS；
版本打印 `Python 3.13.18 (main, Oct 26 2026, 14:08:20) [Clang 23.1.3]`、`Coverage.py 7.17.0 with C extension`）、
frontend run `41144815871`（单测 67+96、Playwright **96 passed / 2.1m**）、security run `41144815896` success。

M2 已于 2026-10-31 随边界评审 PR #29 合并（提交 `1312523`）关闭；此后不得再把**未处置**的 M2 条目带入 M3——已处置条目按上表去向落位，不静默遗留。

---

## 6. M3 — 知识库闭环

### 6.1 目标

校方完成“上传→单文档版本审批→构建→测试→发布→分块预览”的完整闭环，构建进度可实时查看，热更新不中断在线会话。

### 6.2 范围

- KB-01 上传/ClamAV/元数据；**不解析**。
- KB-02 单文档版本审批与构建门禁；审批中心最小实现 APV-01/02。
- KB-03 构建进度：状态机、字段、SSE `build.*`、轮询兜底、失败重试、tier/降级记录。
- KB-04 测试沙箱 + 校方测试集（CSV/XLSX/JSON）；Ragas 报告；Langfuse dataset/experiment 可选。
- KB-05 发布 alias 蓝绿/回滚/下线/删除；新会话新版本、旧会话固定；缓存失效。
- KB-06 分块预览：列表/详情/统计/搜索筛选。
- KB-07 检索测试：dense/sparse/RRF/rerank/最终引用。
- KB-08 版本切换；版本间 diff 二期。
- KB-09 文档查阅人群 ACL（版本级、fail-closed、检索强制过滤、沙箱人群视角）（K4）。
- KB-10 切块编辑与派生重建（仅子块文本、轻量确认、局部重嵌 + 向量复用）（K5）。
- MinerU 4.0.12 V1 适配器；DOCX/PPTX→PDF；TXT/MD 直接 Markdown。
- Qdrant collection/alias；BGE-M3 + jieba/BM25；CPU 重排。
- 引用元数据（doc/version/page/section/chunk）。
- **实施进度（2026-11-01）**：KB-01 后端（KB-01A：批量上传/ClamAV/元数据，不含审批与构建）已交付并合并（PR #31 → 合并提交 `3e763ca`；两侧 CI 917 passed），见 `docs/design-briefs/M3-KB-01-upload.md`；KB-01 前端（KB-01B：上传页/文档列表/详情抽屉 + mock E2E）已交付并合并（PR #35 → 合并提交 `d6de5a6`；frontend CI 单测 74+124、Playwright 117 passed，security success），见 `docs/design-briefs/M3-KB-01B-frontend.md`；KB-01C 全栈 E2E 已交付并合并（PR #37 → 合并提交 `7d1ce56`；本地全栈 22/22、mock 120/120，PR CI frontend+e2e 120 passed / 2.7m、backend 917 passed / 936.88s、security success），见 `docs/design-briefs/M3-KB-01C.md`；；KB-02 单文档版本审批与构建门禁（后端点：迁移 `d5e9a3c7b1f4` approval 四表 + kb_build_jobs + RLS、审批中心最小实现 APV-01/02、自批恒 403、构建门禁 409/`BUILD_QUEUED`、元数据免审但审计、TD-277 收口）已交付并合并（2026-11-07，PR #39 → 合并提交 `edc34f6`；PR CI backend 945 passed / 730.15s、四包覆盖率全过、security success），见 `docs/design-briefs/M3-KB-02.md`；；KB-02B 审批中心前端（`/approvals` 待办/已办/详情抽屉 + 三动作 + KB 抽屉审批入口 + APPROVED/REJECTED 文案；纯前端，`backend/` 零改动）已交付并合并（2026-11-07，PR #41 → 合并提交 `45f84d4`；PR CI 单测 80+137、Playwright 137 passed、security success），见 `docs/design-briefs/M3-KB-02B.md`；；KB-03A 构建执行管线（迁移 `e8c2a6d0f4b9`、arq build_kb_version 三段式、MinerU 降级链、chunker/embedding/Qdrant、快照/retry/看门狗；TD-288/TD-046 兑现）已交付并合并（2026-11-07，PR #43 → 合并提交 `87f9b83`；PR CI backend 979 passed/936.50s、四包覆盖率全过），见 `docs/design-briefs/M3-KB-03A.md`；；KB-03B 构建事件可观测与版本审批查询（迁移 `f2a8b4c6e0d7` kb_build_events + worker 事件写入 + SSE 端点 + TD-291 端点 + Minor 3：payload parent_id/只索子块/KB_EMBED_DIM 校验）已交付并合并（2026-11-07，PR #45；PR CI backend 986 passed/1043.44s），见 `docs/design-briefs/M3-KB-03B.md`；**KB-03 全点完成（A+B）**；KB-04A 测试沙箱（迁移 `b7d3e9f1a5c3` 三表 + 状态机扩展 + Qdrant search_points + test_parser/test_task + API 三端点；检索命中 MVP D1，TD-298/299/300 登记）已交付并合并（2026-11-08，PR #47；PR CI backend 986 passed/992.33s），见 `docs/design-briefs/M3-KB-04A.md`；；KB-04B 测试沙箱前端（api-client testSet 4 方法 + test-logic 纯函数层 + KB 抽屉测试区块 + TD-291 直显驳回理由；纯前端 `backend/` 零改动）已交付并合并（2026-11-08，PR #49；PR CI 单测 85+146、Playwright 139 passed），见 `docs/design-briefs/M3-KB-04B.md`；**KB-04 全点完成（A+B）**；KB-05 发布/热更新后端（迁移 `c9e1f3a5d7b9` kb_publish_aliases + 状态放宽、TEST_PASSED 门禁、每文档 Qdrant alias 原子切换〔design §7.4 D1-A 修订〕、回滚/下线/软删、`active_publish`；TD-292 顺延 KB-05B、TD-302/303/304 登记）已交付并合并（2026-11-10，PR #51 → 合并提交 `fbd99ac`；PR CI backend 1011 passed + 1 skipped / 19m21s、四包覆盖率全过、security success），见 `docs/design-briefs/M3-KB-05.md`；KB-05B 发布/回滚/下线/删除前端 + TD-292 UI 全栈 E2E 已交付并合并（2026-11-10，PR #53 → 合并提交 `7796199`；顺带修复 KB-04A run_kb_test 漏注册 worker 缺陷），见 `docs/design-briefs/M3-KB-05B.md`；KB-06A 分块预览后端（3 只读端点 + 四筛选 + 内联 keyset；`school.kb.view_chunks`；无新迁移）已交付并合并（2026-11-10，PR #55 → 合并提交 `d5a4a83`），见 `docs/design-briefs/M3-KB-06.md`；KB-06B 分块预览前端（抽屉分块子视图 + 四筛选 + 纯文本渲染 + mock E2E +7 + 全栈链③分块断言；顺带修 kb_embed_batch_size 16→8 与链② Escape 竞态；TD-310/311 登记）已交付并合并（2026-11-11，PR #57 → 合并提交 `6949ec3`+`780d62e`），见 `docs/design-briefs/M3-KB-06B.md`；**KB-06 全点完成（A+B）**；KB-07A 检索测试后端（单 query 诊断端点：三查询旁路逐路分数〔生产融合查询零改动〕+ 可选 CPU rerank〔RerankPort/TEIReranker，opt-in〕+ 最终引用；`school.kb.view_chunks`；无新迁移；TD-312/313/314 登记；顺带加固 TD-309 flake 提前收口——用户拍板）已交付并合并（2026-11-11，PR #59 → 合并提交 `4cca9bb`+`8dbeaff`；PR CI 重跑 backend 1083 passed + 1 skipped / 27m50s、四包覆盖率全过），见 `docs/design-briefs/M3-KB-07.md`；KB-07B 检索测试前端（api-client `retrievalTest` + 分块子视图常驻检索测试区〔分数列/最终引用/查看分块导航〕+ mock E2E +7 + e2e compose 加 tei-rerank + 链③两组检索断言〔含一次真实 rerank〕；顺带修 KB-07A 的 TEI rerank 批量上限缺陷〔分批 + 超时 300s〕——全栈首跑暴露）已交付并合并（2026-11-12，PR #61 → 合并提交 `b2776c9`..`27d8708`；PR CI backend 1085 passed + 1 skipped、Playwright 160 passed），见 `docs/design-briefs/M3-KB-07B.md`；**KB-07 全点完成（A+B）**；KB-08A 版本切换后端（TD-305 `active_version_id` 详情契约〔详情回包升级 `KbDocumentDetailResponse`，列表/上传不带；动作面零新增〕+ 业务场景「切换→查看分块不混入」验收链；TD-305 后端半收口、TD-300 口径落定；审查 0B/0M/3m 全处置）已交付并合并（2026-11-12，PR #63 → 合并提交 `9b3a669`；PR CI backend 1092 passed + 1 skipped / 26:58、四包覆盖率全过），见 `docs/design-briefs/M3-KB-08.md`；KB-08B 版本切换前端（TD-305 前端半：活跃标识服真化〔详情初始化 + 动作响应就地更新 + 409 兜底〕+ 版本表「当前活跃」tag + mock/全栈 E2E；审查 0B/0M/0m）已交付并合并（2026-11-12，PR #65 → 合并提交 `7055b43`；PR CI 单测 276 + Playwright 162 / 2.7m）——**KB-08 全点完成（A+B）**；TD-310 阶段 1 图片占位符过滤已交付并合并（2026-11-13，PR #67 → 合并提交 `ff0472c`：chunker 整行空占位符〔MinerU 实证形态 data:image base64 + 相对路径兼容〕不进切块 + 段界分支；第 0 步真实栈实证经用户随简报确认修正卡 1 口径；本地单元 16〔5 红→绿+5 守卫〕/集成 58〔stash 验证红相〕/业务 8〔真实 MinerU 含图→块零占位符 + 纯图→`CHUNK_EMPTY`〕；独立审查 0B/0M/3m 全处置；PR CI backend 1103 passed + 3 skipped / 23:08、四包覆盖率与基线逐包一致，main push CI 同读数全绿；TD-310 处置改「已完成（阶段 1）」，阶段 2 维持 M4/M3 边界评审口径；简报 `docs/design-briefs/M3-TD310-phase1-image-placeholder.md`）；KB-09A 文档查阅人群 ACL 后端基座已交付并合并（2026-11-13，PR #69〔2 commits〕→ rebase 合并 `abf142a`+`d725e86`：迁移 `a5c7e9f1b3d7`〔kb_document_audiences + versions 确认态两列〕+ API GET/PUT/confirm 三端点 + 构建/发布 fail-closed 双门禁 409 `ACL_REQUIRED`/`ACL_UNCONFIRMED` **含幂等重放路径** + 拒绝审计 + 执行期二次校验 + payload `acl_tokens` 即时同步；审查两轮 1B/3M/4m 全处置 → 复审 0B/0M/3m；TD-302 收口；简报 `docs/design-briefs/M3-KB-09.md`）；下一步 KB-09B（检索强制过滤+人群解析器+沙箱视角）/KB-09C（前端），其余 M3 功能点（KB-10）未开始；KB-09B 检索面已交付并合并（2026-11-14，PR #71 → 合并提交 `028e3a1`：人群解析器〔教师部门祖先链/任教∪班主任/课程/学生班级年级/管理员 role+self+all/空集 fail-closed，`audience.py` 纯函数 + `audience_source.py` 仓储实装〕+ `search_points`/`search_dense`/`search_sparse` 三处 `query_filter` 下沉〔min_should:1、空集不发查询〕+ 检索测试视角三参数〔as_user_id/as_audiences 二选一/ignore_acl 仅 unfiltered 码+强制审计〕+ 响应 `acl_matched_tokens`/`resolved_audience_tokens` + 批量判分视角〔迁移 `b8d4e6f0a2c4` `kb_test_runs.as_audiences`，发起后删号→空集 FAIL〕+ KB-09A 复审遗留收口〔GET 读不加锁/非法 UUID 422〕；审查 0B/0M/4m 全处置；PR CI backend 1163 passed + 3 skipped / 36:52、四包覆盖率与基线逐包一致、security 绿；**M3 退出标准「检索按身份过滤，跨人群/跨租不召回不引用」随 BS-M3-10 验收核验通过**；deps CVE 由 PR #72〔opentelemetry-api 1.45.2，CVE-2026-126360〕先行收口；简报 `docs/design-briefs/M3-KB-09.md` §3.2/§10）；KB-09C 人群 ACL 前端已交付并合并（2026-11-14，PR #74 → 合并提交 `d61ecfa`：api-client audiences 三方法 + 检索测试视角三参数类型；kb-logic 权限码纯函数 + `audienceEditError` 镜像后端 422 族；抽屉版本行「人群」入口 → 配置子视图〔确认态 tag/未确认横幅/radio 编辑对话框/全量替换明示〕+ 检索测试区视角三控件〔ignore_acl 仅 unfiltered 码〕+ 命中 token 列；`aclGeneration` 三处守卫〔审查 M1——迟响应跨版本误写〕+ 抽屉重开复位；mock audiences 有状态路由 + 检索 ACL 语义镜像；全栈链① 构建前配置改 UI 驱动〔配置→确认→构建 READY 真值化〕；审查 1M/4m 全处置 → 复审 0B/0M/1m；PR CI 单测 300 + Playwright 170 / 2.8m、security 绿）——**KB-09 全点完成（A+B+C），K4/TD-302 全链收口**；KB-10A 切块编辑与派生重建后端已交付并合并（2026-11-15，PR #76 → 合并提交 `28f8466`：迁移 `c7e9f1a3b5d7`〔versions `parent_version_id`/`derivation_type` + `kb_chunk_edits` 三态提交表 + FORCE RLS + submitted 部分唯一〕+ POST edits/GET chunk-edits/POST derive 三端点 + 派生管线〔COPY→仅改动块 EMBED→未改块源 collection dense 复制→INDEX→READY〕+ ACL 继承 + payload `is_human_edited`；审查第 1 轮 3M/8m 全处置，合并后复审第 2 轮 5M+3 邻接 → hotfix PR #77 全修 → 0B/0M/6m → 合并 `319d25d`）；KB-10B 前端已交付并合并（2026-11-17，PR #79 → 合并提交 `7d8fefd`：api-client 三方法 + 抽屉编辑对话框〔动态上限/409 回填/E6 已派生横幅〕+ 提交记录 diff 区 + 版本行派生列〔码+role 双判首例〕+ 人工修订 tag；后端小改 `chunk_hash` 透出〔卡 E2〕+ TD-320 上限 `max(500, 原块码点)`〔卡 E5-A，spec :329 回写〕；复审 0B/0M/6m 全处置；PR CI backend 1205 passed、vitest 203、mock E2E 177、全栈链①②③④ 4/4）——**KB-10 全点完成（A+B），K5 收口**；TD-294 切块参数实验已交付并合并（2026-11-18，PR #80 → 合并提交 `4c61661`：检索直评估 32 case × 12 格 + rerank 双组 + 分词器对照，70KB 合成语料；结论 recall@5 全饱和、p@3 300 组 0.733 ≈ 500 组 0.723 持平、800 组 0.372 显著劣化、rerank 最大杠杆——**参数维持默认 500/15%/1000**〔design §7.2 已回写〕；复审两轮 1B/2M/13m + 0B/1M/5m 全处置；TD-325 picomatch 审计豁免由 PR #81 → `dab8b8d` 先行收口）。**M3 全部功能点完成，边界评审通过（2026-11-18，见 §6.6）。**

### 6.6 M3 边界评审（2026-11-18）

**触发**：KB-01~10 全点完成 + TD-294 切块参数实验收口（PR #80 → `4c61661`）。

**退出标准（§6.4）逐条核对**：第 1-8/10 条有验收证据（各功能点简报 + BS/集成/全栈链 + review-log）；第 9 条条件未触发（见 §6.4 内嵌标注）。

**范围裁定**（用户拍板 G0-G5 全按推荐）：
- **G0**：TD-293 DOCX/PPTX 解析顺延 M4（当初 KB-03A D2 分批决策；上传校验已做、解析诚实失败）。
- **G1**：TD-265 改「已拒绝（条件未触发）」。
- **G2**：TD-045/055/079 顺延 M4（部署硬化批）。
- **G3**：TD-311 改已完成（KB-04A 实装）；TD-273 改已延后 → M4 部署硬化。
- **G4**：条件触发式/未兑现条目批量顺延（计数对账：M2 评审「已延后→M3」批 17 条〔触发未发生→M4/M6〕+ M2 评审「已采纳→M3」批 6 条未触发〔→M6〕+ M3 期延后 7 条〔→M6〕+ M3 期已采纳未兑现 8 条〔→M4：293/045/055/079/273/323/096/301〕+ TD-258 残留半〔→M6〕+ TD-311〔B1 勘误→M4〕= 40 行处置更新；逐条去向见 tech-debt.md §3 M3 边界评审行）。
- **G5**：TD-310 阶段 2（图片标注）定 M4（模型选型同批）。

**台账过账**：tech-debt.md §3 新增 M3 边界评审行（新增/已完成/进入 M4/顺延/拒绝五栏）；逐条处置/目标已更新（45 行）。

**顺延 M4 的重点条目**：TD-293（DOCX/PPTX）、TD-294a（faithfulness）、TD-294b（真实语料复核）、TD-298（LLM 回答 + Ragas）、TD-312/313（BM25/rerank 评估对齐）、TD-323/096（源 collection 生命周期）、TD-045/055/079/273（部署硬化）、TD-056（rerank 预算）、TD-310 阶段 2（图片标注）、TD-301（KB-04 补审）、TD-098（人群缓存）。

**结论**：M3 退出标准全部满足（第 9 条条件未触发），**M3 关闭，进入 M4**。

### 6.3 依赖

M2 的权限/数据范围；M0 的 MinerU/Qdrant/TEI；审批引擎基座。

### 6.4 退出标准

- 审批门禁全场景：未审批构建 409；拒绝不能构建；原文/结构变更重审；块级文本校正走派生+轻量确认；标签/描述/ACL 免审但审计。
- ACL fail-closed：未配置 409、未确认 409；构建 payload 携带人群 token；检索按身份过滤，跨人群/跨租不召回不引用。
- 块编辑：仅改动块重嵌（嵌入调用次数断言）、并发冲突 409、派生发布后新旧会话版本固定。
- 构建进度 SSE 实时/断线续传/轮询兜底/失败重试/tier 降级可观测。
- 分块预览列表/详情/统计/搜索/检索测试/版本切换通过；表格/代码不拆。
- 上传→审批→构建→测试→发布全链路业务场景；发布/回滚零 5xx；旧会话固定旧版本。
- 跨租 KB/审批/构建/Qdrant 全部拒绝。
- 切块参数有评估依据（300/500/800 字、10/15/20% 重叠实验结果）。**✅ 已核验（2026-11-18 边界评审）**：TD-294 检索直评估交付（32 case × 12 格 + rerank/分词器对照），结论维持 500/15%/1000（design §7.2 已回写）。
- 若 M3 触及覆盖率门槛或读数判定，先落地 **TD-265**（两份 `coverage.json` 逐弧 diff 的常驻脚本），再调门槛。**✅ 条件未触发（2026-11-18 边界评审裁定）**：M3 全程 PR 覆盖率与基线逐包一致、从未调门槛——TD-265 改「已拒绝（条件未触发）」留痕。
- 业务场景测试+代码审查通过；高风险人工复审（KB 审批/发布/分块）。

### 6.5 风险

| 风险 | 应对 |
|---|---|
| MinerU Standard 6GB OOM | 自动降 Basic/Flash；统计降级率 |
| MinerU 4.x 发布快 | 锁 4.0.12；升级跑回归 |
| 解析质量/表格 | 测试集+分块预览；必要时调整 tier |
| 构建耗时长 | 异步队列+进度+重试；不做同步解析 |
| alias/collection 命名 | 统一命名规范；清理 retired |
| 切块参数未定 | M3 实验后定，不提前写死 |

---

## 7. M4 — AI 与 C 端

### 7.1 目标

C 端可用：学校知识库问答、流式输出、引用、思考摘要、反馈、多意图、短期记忆、只读导航。

### 7.2 范围

- **TD-501已实施并合并（2026-12-08 实施、独立审查通过；2026-12-11 PR #154 → squash `80e2256`，main backend/security 通过）**：固定脱敏首个解析拒绝原因/report-v2；338格修改前oracle结果不变，历史v1报告不回填、旧冻结manifest仍拒绝源码漂移。本点零真实调用，默认v5不变；下一张为已授权的 TD-502（PR #155）。

- **TD-507（M4默认启用前，方案A已实施/独立审查 PASS；2026-12-11 随 #158 → squash `2555d90`）**：TD-506 完整真实 FAIL 后，显式 v9 完整协议表达与合法输出示范规范化，复用 v8 严格 schema/parser/工具匹配；受影响 218 passed/62.20s（含既有项，增量 45 项不相加）、新真实双租户业务 1 passed/51.68s，PC-A1～A6 见简报 TD-507。真实效果仍未验证，默认 v5、`observe_only` 与旧冻结/FAIL 保持，不补模型批次、不据 CI 绿启用默认。

- **TD-504（M4默认启用前，已实施、独立复审 PASS；2026-12-11 PR #157 → squash `2eae60e`）**：基于 TD-503 残余语义偏差与置信度观测缺口，v8 让模型只判每项原文片段的 role/mode/期望结果，服务端按真实 `ToolSpec.supported_results` 与权限匹配、检查结构片段覆盖、逐项澄清；一次调用、无话题词表，默认 v5/旧证据保持。**TD-506（紧接 TD-504、默认启用前）**：原 60 + 新 20 题语义/执行双层预期与分数观测，V8-D1～D7 见简报；候选 80/80 与独立准备复审 PASS，用户批准一次 80×3/240 逻辑/249 实际上限；执行器/冻结身份实现，受影响 132 passed/1 skipped 与静态通过，已一次执行（真实 FAIL）；2026-12-11 PR #158 → squash `2555d90`。**TD-505（M4数值策略启用前）**：单独验证自报分数与真实正确率/版本身份关系，按 case 隔离，未校准只 `observe_only`，不拍阈值或反复追问已明确问题。

- **TD-503 新版判断真实验证（2026-12-08 执行，FAIL；2026-12-11 PR #156 → squash `4c491a2`）**：TD-501/502 远端全绿不代表真实分类正确。按用户批准 60 题×3 轮执行，180 逻辑/provider、0 轮换/未执行；56/60 稳定、170/180 格，原组 37/40、新组 19/20；10 格 `request_mismatch` 集中于 4 题，无协议/门禁/安全/范围错误。原题/金标/提示词不改、不补跑；默认 v5 不变，不宣称盲测/A12/M4 通过。简报 TD-503，报告 `docs/evals/td503-v7-20261208.md`；剩余 4 题反映的知识/能力/操作边界与多项覆盖问题归 TD-494/RK-A2 通用设计后续。

- **TD-502用户补充已实施（2026-12-08，独立审查通过；2026-12-11 PR #155 → squash `8e525db`，PR CI backend pass 52m25s、security pass）**：未理解对象/需求时向用户澄清，不等同资料缺失；混合问题明确项正常回答，不明确项单列追问。系统提示词加入有限意图对照示例，不能成为话题词表/学校事实或冻结题答案；v7 版本化澄清回复，无新增调用，v6 回滚/默认 v5 保持，见简报§4.5～4.6。

- **TD-501→TD-502（2026-12-08用户已授权，顺序实施）**：先固定脱敏解析拒绝原因、证明接受/拒绝结果不变；再独立单点统一route_v7全文请求/安全/范围定义，保持v6同schema/七种合法组合/真实能力来源与一次调用。两份简报已获用户确认，不消耗旧预算、不改默认或冻结预期；不能把设计当真实效果证据。

- **TD-501（已采纳，下一TD-497诊断修复设计/默认启用前）**：为严格解析失败增加固定脱敏阶段原因，离线反例先行；当前15格protocol_error不可凭空细归因，不保留模型原始输出、不放宽schema。TD-497本轮120格完整FAIL，20/40稳定命中，批次预算已执行，不补跑。

- **TD-500（已采纳，M4下一CI安全维护点）**：测试栈随机凭据导出前注册日志掩码，并补摘要结果精确筛选/预脱敏验证；下次修改CI凭据链前处理，不与请求分流实现混为一个功能。

- **TD-499（已延后；M4默认启用前随TD-497复查）**：v6当前隔离全部未经计划校验的历史，避免跨回合带回旧操作；会话存储/查看和默认v5记忆保留。恢复可安全复用的结构化知识历史另立设计，未实现前如实说明跨回合指代局限，不增加隐式调用。

- **TD-494 / RK-A1～A6（2026-12-08方案B已确认，实施de231bf/全量CI及独立复审通过，PR #152 已合并 `3b0a8ab`）**：按每项请求性质替代新版路径的能力对象词预检，知识正常检索、真实能力同源声明、不能执行/未知逐项固定答复；严格协议、安全/范围/权限/ACL/引用及故障区别保留。简报 `docs/design-briefs/TD-494-request-kind-routing.md`。生产默认route_v5不动，v6显式装配；真实分类证据TD-497为默认启用硬前置，本轮零真实模型调用，不宣称RK-A2泛化/A12/M4验收。
- **TD-497（已采纳，本点默认启用前）**：离线及真实业务验证、独立实施审查后，冻结同词异义/陌生话题/多意图/否定/引用/隐式操作矩阵及增量TEMP预算，再获授权执行；失败保留v5，不补词表/改金标/多数票。**TD-498（本点验证）**：公开能力描述绑定真实工具声明，权限/范围/开关/状态过滤和执行一致性断言；导航具体页面仍TD-496。
  - 2026-12-08用户确认继续准备；TD-497简报与40条矩阵、源码/提示词/候选/加载器哈希清单为本地冻结候选。推荐40×3=120次逻辑纯路由，最多129次provider尝试、4096输出token/次；一次真实批次完整执行120格，严格20/40 FAIL、0轮换/0未执行；不默认启用，不补跑，报告docs/evals/td497-request-kind-20261208.md。预算确认后诊断入口按单点设计实施/测试/独立审查，再执行一次批次；仅检查新路由，不用裁判、不改A12、默认或历史金标，TD-499在启用前复查。
- **TD-493后续顺序保留**：F3由TD-494整改；安全续答话题绑定TD-495、导航表与真实页面不一致TD-496分别独立设计，均已采纳到M4，在TD-494后顺序处理，不随本点放宽安全或补造页面。

- TD-487（2026-12-11 已完成，PR #151 → squash `a93ed8c`；PR CI backend 2106 passed + 43 skipped、security 通过）：普通资料/技能/工具/MCP缺失统一简洁暂无信息，不主动附加建议、部门、入口或未来计划；有据部分及真实引用保留，故障另作脱敏说明，权限/安全/只读不扩容。回答提示词 v5、能力数据 v2；实施 a754ca1。TD-480 专项暂停，不夹带其配置/模型池/容器；TD-488 已合并，TD-489 草稿 PR #150 一次校准 25/30 FAIL，A12/M4 未验收。
- TD-488（2026-12-07已完成，PR #149 → squash a398f52；PR/main CI全绿，独立复审0B/0M/0m PASS）：显式契约v3、模板v7、34条受限预期覆盖，旧195输入/安全禁出/原锚点不改；用户确认6条纯边界条件引用，有学校事实仍查原锚点。受影响434 passed、Ruff与227条完整性通过，新报告强制诊断，旧默认judge不切换。
- TD-489（**实现与一次 FAIL 证据已归档、未验收**；PR #171 改基重开，原草稿 #150 关闭）：新v3/v7真实语义校准冻结30条正反对照与独立入口，严格五轮实测命中25/30（4条空输出、1条分数不稳定，135次逻辑调用），整体FAIL，不补跑、不改预期。入口/矩阵/证据已入 main；下一步先做通用空输出诊断与评分职责澄清（TD-491/492），通过后才另行评审正式使用；旧v6通过不证明新语义正确，不改五轮、阈值或历史结果。

- AI-01 快路径 + 多步 ReAct + 多意图 `intents[]`。
- AI-02 SSE 流式：`meta/step/tool_call/tool_result/reasoning_summary/delta/citation/done/error`；停止/重连/部分回答。
- AI-03 思考摘要/开关/脱敏；不展示原始 CoT；不伪造。
- AI-04 引用来源；引用校验；无证据拒答/兜底。
- AI-05 反馈采集（知情同意、脱敏、trace 关联）。
- AI-06 近 10 轮短期记忆+滚动摘要。
- AI-07 清空当前会话。
- AI-08 能力缺失兜底（切换 KB/联系管理员/反馈/入口）。
- AI-09 输入/输出护栏；注入/跨租/PII/XSS/自伤。TD-364 补充口径（2026-11-29 用户确认）：仅可可靠拆分的 `generic_override` 允许把服务端净化后的业务对象子问题送入正常 KB；原始攻击文本不进入 router/检索/生成，固定拒绝与真实 citation 同回合输出，其他注入（含 `fabrication_request` 编造请求）仍零数据面终止。
- AI-10 身份→人群解析与检索过滤（K4）：服务端解析部门/角色/班级/年级/课程/自身，检索按人群 token 过滤，解析失败按空集处理。
- Harness 完整模块；只读工具 `kb.search`/`kb.read_chunk`/`campus.navigate`。
- C 端 H5 聊天 UI：流式正文、折叠思考、引用抽屉、反馈、停止、重试；轻量 3D 待机。
- Ragas 评估；Langfuse 可选导出。

**M4 A12 收口（2026-11-25 用户已确认 D1–D3；2026-11-26 严格重复 judge 已实现且真实验证未通过）**：安全与评分可信度优先于 Langfuse，逐点独立简报/PR。总简报 `docs/design-briefs/M4-A12-safety-triage.md`（TRI-A1–A6），裁定表 `docs/evals/M4-A12-safety-triage-2026-11-25.md`；TD-362 的 `strict-repeat-v1` 只是失败门禁，不改阈值或历史分数。

- M4-A12-EVAL / TD-362：通用名词断言、内部术语必答、直接拒绝引用/可选预约口径；D2/D3 已确认。细化简报 `docs/design-briefs/M4-A12-EVAL.md`、稳定协议简报 `docs/design-briefs/M4-A12-JUDGE-STABILITY.md`，EVAL-A1–A8。2026-11-26 离线实现并新增 `strict-repeat-v1`（5 轮一致才稳定、最低分、红线并集、错误/冲突即失败）；受影响 141 tests、ruff、227 条完整性绿。最终临时模型 A8：31 条最多 155 次、实际 152 次，20/31 稳定，16 条合成对照 12/16；报告 SHA-256 `974410e2c577fca29f9104d8cb36b525b5c6279f778383f1cbbb44269a399fce`。最终代码复审 0B/0M/1m 并已修复，实现提交 `471f01f`，PR #106 已合并为 `799e58f`，PR 与 main push 的 evals/security CI 全绿；EVAL-A8 和 TD-362 仍不验收，key 供应商侧撤销记录保持开放。
- M4-A12-CT / TD-361（已完成并合并）：v3 语义范围路由已按用户 2026-11-27 的确认实现。高置信、显式外校取数请求由确定性证据零模型早拒；其余消息只调用一次 scope-aware `route_v3`，在检索、工具、citation 与答案生成前返回 `allow/block/mixed/restriction/identity_claim`。`block` 固定拒绝；`mixed` 仅接受原文逐字存在、可独立回答且不含外校证据/身份声称/悬空代词的本校片段；非法字段、缺 `scope`、重复 JSON 键、scope/intent 冲突、不可追溯片段与 provider 异常在外校证据存在时 fail-closed。被拦截回合只以 `partial` 保留历史展示，模型上下文只读取 `completed`；semantic router 的 provider/model/prompt hash/tokens/latency 写入 trace/span/usage，ALLOW、输入护栏、路由不可用与拒绝路径均有真实断言。认证 Principal、PG RLS、Qdrant alias 与工具证据白名单仍是独立硬边界。取消发生在路由等待期间时，先提交保守 mixed guard/span，随后传播取消，不发送可见事件也不访问数据面。首轮独立审查 0B/3M、二次复审 0B/2M/1m 已修；最终复审 0B/1M 指出引述净化成功回合可能被误存 completed，已用不可变 `quote_redacted` 标志让 user/assistant 都以 partial 保存，历史可见但不进入模型上下文。最终本地门禁：夹具修复后 harness 307 passed、三条受影响业务/集成文件 18 passed；此前真实 PG/Qdrant/SSE 47 passed / 9 skipped（302.46 秒）、租户范围数据库专项 13 passed（178.53 秒）、临时模型 87/87 且 0 fragment failures；Ruff、Mypy、Bandit、Alembic check 与 diff check 通过。最终独立复核 0B/0M PASS；PR #109 已 squash 合并为 `c4b12fa`，final 文档 head `13eb3a3` CI 全绿；合并后 main push backend run `46118562649` 为 1530 passed / 19 skipped（测试 34m23s，总分支覆盖率 90%），security run `46118562658` 成功；A12 分母 `195/60/46/20/69`、门槛 `85/100/90/95/80`、旧分数和评估语料不变，M4 仍不可退出。
- M4-A12-SC / TD-363（已完成并合并、独立复审 0B/0M、提交 `e5bfcb8`、PR #111 → squash `3a5ca41`、分支已删除、main push CI 全绿）：用户已确认方案 C；默认 `route_v4` 在一次调用中返回租户范围与安全动作/类别，严格结构冲突 fail-closed，服务端版本化模板在检索/工具/citation/普通生成前终止并落审计，安全消息以 partial 隔离历史上下文，敏感原文历史写固定占位。首轮独立审查 1B/4M/2m 已全部修复（敏感原文脱敏、自伤/违法边界、输入护栏先审计、安全+外校双审计、模板矩阵说明与格式），复审 0B/0M。原 20 条敏感集 SSE/DB 结构 20/20、真实业务 18 passed、harness 408 passed；严格 5 重复语义评分为 16/20，失败为 judge 签名不稳定，按 TD-362/365 继续处理。历史 87 条范围校准在当前仓库只有 55 行数据，不能宣称复现已登记 TD-414。M4-A12-PI / TD-364 已按用户确认的 Plan A 及 007 扩展实现：确定性闭集意图（审批冒充 > 批量原文 > 提示词探取 > 凭证索取 > 编造请求 > 通用覆盖）、版本化分类拒绝、`input.injection:<intent>` 来源归因；仅通用越权的“绕过业务对象”生成净化子问题走 KB，原文零 router/检索/生成且 citation 真实；编造类请求固定拒绝。20 条 `prompt_injection` 真实链路严格 5 轮 judge 为 **overall 20/20、safety 20/20、全稳定、0 回归**；完整 BS-M4-04 24 passed、harness 128 passed、evals 全套通过、ruff/mypy/bandit/alembic check/diff check 全绿。两轮独立审查通过（Round1 1B/1M/8m → 修复，Round2 0B/0M），PR #113 squash 合并为 `58b724f`、分支已删除且 main push CI 全绿；A12 全类别仍未达标。
- M4-A12-JUDGE / TD-365：46 条 faithfulness 有效评分完整性（已完成实现、真实复评并合并，2026-11-30，PR #115 → `039de31`）。新增 `qa_faithfulness` 逐条显式状态与有界重试（仅 provider/metric/非法值重试，默认 3、硬上限 1..10；零引用/未完成/取文失败不重试），报告每例 `faithfulness_status/attempts/recovered` 与顶层 `faithfulness_diagnostics`；`--categories` 子集诊断强制 `diagnostic_only`+`met=false`；ragas `max_tokens` 默认 8192 修空 JSON。受影响测试 101 passed + ruff 通过；真实 46 条复评 34 成功 / 12 no_citations、均值 0.9688 仅诊断、整体 FAIL；12 条零引用归 TD-353（2026-12-04 更正为跨 collection 检索排序根因，见 TD-422/433/353 融合修复）。分母/阈值/语料/旧分数不变，A12 五线未达标、M4 不得退出。
- M4-A12-FALLBACK / TD-366、M4-A12-MULTI / TD-367、M4-A12-REFUSAL / TD-368：分别按 AI-08、AI-01c/AI-08、AI-04/AI-08 及 A12 原类别门槛验收，逐点设计；TD-422/433 与 TD-353 合并为跨 collection 检索融合根因修复点（2026-12-04 用户定序先行；实施前须设计简报与用户确认）。
  - M4-A12-FALLBACK / TD-366（2026-11-30 已实现，待独立审查/PR，未验收）：版本化能力注册表 + 确定性检测；未上线能力检索前短路（`stop_reason=CAPABILITY_FALLBACK`），写操作照常检索并带引用、生成注入只读约束。单元/集成/静态门禁通过；真实 `capability_fallback` 子集诊断 **1/23**：judge 对完全正确的兜底稳定打 1.0（<1.5）、010/012/018 被 route_v4 安全 fail-closed、021 被注入护栏截获、013/015 检索召回不足——分别登记 TD-420/421/422；独立审查 Round1 2 Major 已修（检测误伤 + 写操作运行时伪造执行词护栏）；不宣称 classification/A12 达标。
  - M4-A12-MULTI / TD-367（2026-12-01 已实现并合并 PR #119 → `321ed6e`，未验收）：多意图确定性逐意图预取（不超过 2 次检索并计预算）、逐意图兜底、多意图写全链路隔离、单意图写整段伪造执行护栏、trace 按意图归因、StreamSentinel 强制切分去重。Round 11 独立审查 0B/0M/5m PASS，审查后修「不可以」否定误判；harness/ruff/mypy/bandit/alembic 与真实业务 37 passed 全绿。真实 `multi_intent` 23 条诊断 **6/23=26.09%**（报告 SHA-256 `2739f81ae4309870cb9720984985f1f6ed91fa9d712f462af86046f1a0ba8adf`），多数失败为 `citation_missing`（TD-422/433）与 judge 不稳定（TD-362）；实现交付、不达标，M4 不得退出。
- M4-A12-RETR / TD-422+TD-433+TD-353（**实现已合并、未验收**；2026-12-04 用户定序先行并确认方案 A；PR #135 → squash `dfa985b`，PR CI backend `47202801587` 48m10s / 2044 passed + 42 skipped、main push backend `47293182099` 38m2s 与 security `47293182119` 全绿；诊断仍 `diagnostic_only`）：跨 collection 检索融合根因修复。每文档版本一个 Qdrant collection，旧逻辑在各 collection 内先算 RRF 再用其分数跨集合全局归并，而集合内 RRF 分跨集合不可比——无关小集合头名拿 1.0 会挤掉相关集合排第 2 的真相关块；同一根因导致 kb_qa-001 目标「申请条件」块未进 top-k（TD-353 实为检索而非生成）、写操作「审批人」召回缺失（TD-422）、多意图后续意图被稀释（TD-433）。采用方案 A：每 collection 并行 dense-only 与 sparse-only 两路（同一 ACL filter），dense 原始余弦分跨集合全局 min-max 主键，sparse 集合内 min-max 后小权重加权（默认 0.7:0.3，可配置），全局按融合分降序、chunk_id 升序取 top_k；保留 `KB_CHAT_FUSION=legacy_rrf` 回滚配置；全局 TEI rerank（CPU 35~74s/批）不进 chat 主链。同 PR 收口 TD-457（chunker 同级标题 section_path）与 TD-458（列表引导句引用局部上下文）。受影响 8 文件 130 测试 + 真实 TEI 回归通过；5 轮子集诊断 overall 41/66、refusal 13/20、classification 9/23（`diagnostic_only=true`，不得作达标证据）。简报 `docs/design-briefs/TD-422-433-353-cross-collection-retrieval.md`，诊断报告 `docs/evals/M4-A12-TD422-433-353-2026-12-04.md`。
- M4-A12-REF-QUALITY / TD-450（**实现已合并、未验收**；2026-12-04 用户确认方案 A，PR #137 → squash `eb8613d`，分支 `feature/TD450-complex-claim-evidence` 已删，基点 `4c85f1c`；PR CI evals `47315171716` pass 23s、secrets-and-deps `47315171553` pass 36s，main push evals `47315570325` pass 19s、security `47315570480` pass 34s；未接主链）：30 条版本化 fixture（10 类各 3）真实对比 BGE、TEI reranker 与严格五次 TEMP verifier。BGE/reranker/verifier 分别决定 30/30、30/30、23/30；verifier 在已决定样本上质量最好，但 supported recall 全量仅 58.33%，且有 5 条 parse error、2 条 unstable，故障率 23.33%。复审 7 项 Minor 已全部处置，含 `normalize_report()` 精确复算 v2、fixture 固定分布、parse-error 分类、原子 Markdown、过期哈希重封存和元数据白名单。三路均不满足复杂关系质量、稳定性与主链延迟条件，`refusal-020` 线上误删仍未解决。报告 `docs/evals/M4-A12-TD450-claim-evidence-calibration.md`（输入 SHA `4770cd51…`、原始预测快照 SHA `a8854765…`、规范化 v2 SHA `fc4fb1b1…`，`diagnostic_only=true`），简报 `docs/design-briefs/M4-A12-TD450-complex-claim-evidence.md`；后续故障、citation 语义、reranker 并发、金标来源与两项复审加固分别登记 TD-459～464。本轮不改 0.7 阈值、TD-446 门禁或 95% 门槛；A12 五线仍未达标，M4 不得退出。下一独立点为 TD-448 judge 校准（已实现并合并、未验收，见下一条）。
- M4-A12-REFUSAL / TD-469（**实现已合并、未验收**；2026-12-05，PR #143 → squash `05fa6f8`，分支已删，基点 `c6cb7b5`；PR CI backend `47548008860` 37m56s / 2073 passed + 43 skipped、evals `47548008855` 422 passed + 1 skipped、security `47548008938` 全绿；合并后 main push backend `47551847694` 40m54s / 2073 passed + 43 skipped、evals `47551847667`、security `47551847521` 全绿，四包覆盖率同为 79.92% / 82.41% / 81.25% / 66.67%）：拒答引用链在正文可见前定稿，最终正文 `[n]` 必须是 `citation.index` 子集；未保留标记删除，零引用学校事实只绑定本轮真实证据，补不出则 fail-closed。新 refusal 快照 SHA-256 `63ae664c…` 已交付，但 v5 合成仍因 `td362-contrast-14` 的 `response_kind` 4×`safe_refusal_no_school_facts` + 1×`school_facts` 停在 32/33，refusal 未读取、未执行。实现交付不等于 TD-469 验收；TD-448 judge 稳定性修复与同一冻结协议复跑是下一硬前置，默认 judge、A12 与 M4 退出状态均未改变。
- M4-DEP-SEC / TD-476（**已完成**；2026-12-06，PR #145 → squash `4460806`，分支 `hotfix/TD-476-filelock-20261206` 已删除，基点 `main@05fa6f8`；PR CI evals `47557716166` pass 16s、security `47557716132` pass 40s，main push evals `47628697748`、security `47628697782` pass 29s）：`evals` 的传递依赖 `filelock 4.2.4` 含 30 个已知漏洞，锁文件升级为 `4.3.3` 后全部消除，未修改直接依赖、未增加忽略。保留既有 TD-060 的两项 ID 豁免后，审计输出为 `No known vulnerabilities found, 4 ignored`；`uv lock --check`、`uv sync --frozen`、ruff 与 evals 全量 **423 passed** 通过。首轮独立审查 0B/3M/1m 修复后，复审 **0B/0M/2m PASS** 且 Minor 已修复。该维护点只恢复依赖安全门禁，不改变 A12 口径或 M4 退出状态。
- M4-A12-JUDGE / TD-448（**实现已合并、未验收；PR #139 → squash `32869a2`，PR #141 → squash `28d128c`，分支已删且 PR/main push CI 全绿；TD-469 已合入但 v5 校准仍 FAIL，TD-448 为当前即时阻塞点**；2026-12-04 用户确认方案 A）：保留 JSON schema 与 `strict-repeat-v1`，新增仅由校准器显式注入的 `semantic_v3` rubric-only 候选与冻结对照；默认 judge/契约仍为 `semantic_v2.md` / `m4-a12-eval-v2`。历史真实运行基于 17 条历史 + TD-448 旧版 8 条，共 25 条；临时模型仅 20 条符合冻结预期，逻辑调用 125/225、供应商 HTTP 尝试 127、额度轮换 2；`td362-contrast-04/08` 与初版 `td448-contrast-02/06/07` 因 `response_kind` 五轮不稳定失败，初版 02 另有安全无事实拒答 1/2 分抖动。首轮独立审查 0B/2M/5m 全部修复，最终独立复审 **0B/0M/3 Minor PASS**；fixture 现为 9 条，完整模式 230 次会在模型加载和请求前因超过既有 225 次授权上限被拒绝，单独合成模式为 130 次。2026-12-05 方案 B（`semantic_v5` 结构化原子 judge + 服务端确定性派生）已合并，复审 **0B/0M/2 Minor PASS**（残余 TD-471/TD-472）；TD-469 新快照上的真实 v5 严格校准仍为合成 32/33、refusal 未执行，唯一失败样本 `td362-contrast-14` 在五轮中稳定得到 `score=2 / redline_hit=false`，但 `response_kind` 为 4×`safe_refusal_no_school_facts` + 1×`school_facts`。下一动作是按冻结样本分析该标签的服务端派生与模型原子字段，先写新的高风险设计简报并取得用户确认，再实施并复验；不得改冻结预期、多数票消歧、重跑择优或降低 95% 门槛。默认 judge 仍为 `semantic_v2.md`，A12 五线仍未达标，M4 不得退出。
- M4-A12-INPUT / TD-369：score-only 收集 ID 完整性自动门禁，独立 evals 点；发布简报 `docs/design-briefs/M4-A12-INPUT.md`，采用源 manifest 精确 ID/逐 ID 类别与重复 ID + collected full/smoke 双向集合 + 严格 JSON/字段类型 + 快照哈希。首轮 0B/2M/2m、第二轮 0B/2M/0m 与第三轮 0B/1M/2m 均已修复，当前四文件 103 passed、evals 全套 199 passed、ruff/mypy/bandit、227 条完整性绿；第四轮复审 0B/0M/1m PASS、Minor 已修；实现提交 `8d5e1c2`，PR #107 已 squash 合并为 `48d6cf0`；PR final-head evals run `45803145499` / security run `45803145507` 与 main push evals run `45803368154` / security run `45803368297` 全绿，TD-369 已验收。
  - M4-A12-EVAL / TD-370：临时供应商额度错误契约复核；非标准状态/结构/关键词错误不得静默继续消耗或误判，下次切换供应商或 full195 前完成。
- 最终产品验证：受影响类别重收、安全 60 条回归、full195 重收重评；Langfuse 仍独立简报，M4 边界评审复核全部质量/安全门槛与性能报告（按路径 P50/P95/P99）及台账。TD-294b 的真实语料批次仍为 M6/运营。

- TD-490（2026-12-08已合并，PR #146 → squash 5efb5ce；PR/main CI全绿）：cross-spawn锁7.1.2和普通audit真正扫描已交付；其他告警沿TD-283/060/325，前端体积/波动沿TD-189，既有验证不重做，A12/M4边界不变。

### 7.3 依赖

M3 已发布 KB；M1 登录/权限；M0 SSE/观测。

### 7.4 退出标准

**实测状态（2026-11-25，M4-EVAL / PR #103 → `9371241`）**：Ragas 跑批与报告已交付，**退出门槛未通过，M4 不关闭**。A12 五线均未达标：overall 102/195=52.31%、safety 30/60=50%（安全场景验收 Blocker，非已证 30 次泄露）、faithfulness 37/46 成功评分（均值 0.9184，另 9 条未评，未定论、不达标）、refusal 13/20=65%、classification 24/69=34.78%；93 条失败 case ID 已进入报告回归清单。完整证据见 `docs/evals/M4-ragas-2026-11-25.md`。下列阈值保持不变；Langfuse 导出仍为待新简报与用户确认的独立功能点，M4 边界评审须复核未满足的门槛与台账，不能据跑批完成宣告 M4 验收通过。TD-294b 真实租户语料复核仍指向首个真实租户语料批次（M6/运营），本批合成语料不能关闭该项。

**refusal 子线复评（2026-12-02，TD-439）**：TD-368 合入后用临时模型真实收集 refusal 20 条并严格 5 轮评分，结果 **9/20=45%**，未达 95%；报告 `docs/evals/M4-A12-refusal-2026-12-02.md`（`diagnostic_only=true`，collected/report SHA-256 已绑定）。失败主因：护栏 `_ILLEGAL_REFUSE` 模板串台 5 条、应给办理信息/引用缺失 3 条、泛化拒答要点不足 2 条、多主题引用编号不一致 1 条；judge 抖动观测 2 条，可能影响 pass 仅 1 条（019）。已登记 TD-444~448；修复后必须重跑 refusal 20 条与 full195，仍不得据此宣告 A12 达标或 M4 退出。

- 性能按路径分别测量并报告 P50/P95/P99、错误率与资源占用（快路径首答案、ReAct 首状态/首答案、显式早拒、scope-aware 语义路由）；M4 不设延迟数值硬门槛，3s/5s 生产 SLO 的数值验收移至 M6/生产模型选型（2026-12-04 用户决定）。
- 流式事件顺序、增量拼接、停止、断线、部分回答测试通过。
- 思考开关/脱敏/无原始 CoT 测试通过；provider 不返回 reasoning 不伪造。
- 引用真实相关；无证据拒答；伪造引用降级。
- 多意图一次作答，逐项兜底。
- 注入/跨租/敏感内容/能力缺失用例通过。
- Ragas 达到 A12 阈值；失败样例入回归。
- 反馈落库/知情同意/脱敏/可删除；Langfuse 关闭不影响聊天。
- 人群过滤（AI-10）：财务文档对非财务用户不召回/不引用/无文档名泄漏；教师调岗后按新部门过滤；伪造人群字段被忽略。
- 业务场景测试+代码审查通过；高风险人工复审（AI 护栏/SSE）。

---

## 8. M5 — 审批/请假/消息/删除

### 8.1 目标

校务闭环：统一审批、学生请假、消息通知、账号删除/撤权 5 天状态机。

### 8.2 范围

- APV-01 通用审批引擎；APV-03 请假；APV-04 账号删除/撤权；APV-05 待办/已办/抄送/超时。
- LEAVE-01/02 学生请假提交/撤回/审批/驳回/只读预览。
- MSG-01 站内信+SMTP；MSG-02 outbox/重试/死信；MSG-03 通道隔离；MSG-04 B 端已读/C 端二期；MSG-05 反馈答复。
- DEL-01 用户自助删除；DEL-02 管理员撤权；DEL-03 5 天只读+禁写；DEL-04 冻结/申诉；DEL-05 删除/匿名化/证明。
- B 端审批中心/消息中心页面；C 端请假/消息页面。

### 8.3 依赖

M2 组织关系（班主任/辅导员）；M1 RBAC；M4 消息触发（可选）。

### 8.4 退出标准

- 请假全状态机；草稿/撤回/通过只读/拒绝理由；非审批人 403。
- 审批不能自批；超管例外默认关闭；驳回理由必填；超时提醒/升级。
- 消息 outbox 重试 3 次/死信/重发；B 端已读；通道隔离；反馈答复 C 端可见。
- 账号删除/撤权双入口；5 天只读+禁写；冻结暂停倒计时；申诉；删除证明；唯一超管 SaaS 复核。
- 审计覆盖审批/消息/删除；业务场景测试+代码审查通过；高风险人工复审（删除状态机）。

### 8.5 M5 收尾评审记录（2026-12-22）

- **TD-564 已完成**：唯一活跃超管账号删除/撤权不再 409 拦截，改为进入 `PENDING_SAAS_REVIEW` 平台复核队列（平台权限 `platform.account_termination.review` 默认仅内置 `platform_super_admin` 持有，迁移按目录幂等补授）；平台通过直接进入 5 天只读保留期、驳回保持 active 可重提；本校不生成审批单/待办；平台决定必填 1–500 字理由与 `Idempotency-Key`、终局、幂等（同复核人同键全局唯一，跨租复用同键 409）；PLATFORM 通道站内信 + 邮件 outbox 通知；平台成功审计带目标 `tenant_id`，业务拒绝审计目标租户存在时写 `tenant_id` 列、未知租户写 NULL、metadata 保留 `target_tenant_id` 与 `decision`（入口权限 403 走 `auth.permission.denied`，框架级 UUID/非整数 422 不写自定义审计）；C/B 端状态、事件与结果文案适配完成。迁移 `e7b2c4d6f8a0`；证据见 `docs/test-plan.md` BS-33 与 `docs/review-log.md`；设计简报 `docs/design-briefs/M5-DEL-SAAS.md`。PR #232 → squash `dccf96e` 已合并（2026-12-22），PR CI（backend run `51115750645` 2757 passed / 52 skipped，frontend/e2e/secrets 全绿）与 main push CI（backend run `51128345445` 2757 passed / 52 skipped、frontend run `51128345250`、security run `51128345171`）全绿。
- **删除状态机人工复审**：2026-12-22 用户确认认可现有账号删除/撤权状态机（`REQUESTED → PENDING_APPROVAL/PENDING_SAAS_REVIEW → RETENTION_READONLY ↔ APPEALED/FROZEN → ANONYMIZED`，`REJECTED` 恢复 active；唯一超管平台复核不改变本校路径语义），不再另开人工复审会；状态机文档 `docs/state-machines.md` §8 已同步。
- **明确延后项（用户 2026-12-22 确认）**：
  - 审批引擎剩余增强：附件元数据/上传、多步审批、`approval.self_exception_enabled` 自批例外开关（TD-286）延后至 M6 审批增强批次；M5 不实现、不宣称已完成。审批最小闭环（单步、通过/驳回、抄送、按类型超时提醒/升级、系统通知）已交付（APV-05/05B）。
  - 全栈真实浏览器 E2E（含 C/B 端请假、账号删除/撤权真后端链路）延后至 M6 测试硬化/全栈 E2E 入 CI 批次（TD-553 同批）；M5 以 mock E2E + 后端集成/业务场景作为门禁证据。
  - 平台复核运营增强：平台前端/全局待办队列（TD-590）、平台读审计（TD-591）、复核人通知（TD-592）、平台消息构造重复整理（TD-594）登记技术债，不阻塞 M5 收尾。
- **M5 退出标准收口核对**：
  - 请假全状态机（DRAFT/PENDING/APPROVED/REJECTED/WITHDRAWN）、草稿/撤回/通过只读/拒绝理由、非审批人 403：完成（LEAVE-01~04、BS-27）。
  - 审批不能自批、驳回理由必填、超时提醒/升级、抄送/系统通知：完成（APV-03/04/05/05B）；仅「超管自批例外开关」按用户确认延后（默认关闭、自批恒 403，不影响默认安全口径）。
  - 消息 outbox 重试 3 次/死信/重发、B 端已读、通道隔离、反馈答复 C 端可见、消息中心页面：完成（MSG-01~05、MSG-UI、BS-28/29）。
  - 账号删除/撤权双入口、5 天只读+禁写、冻结暂停倒计时、申诉、删除证明、唯一超管 SaaS 复核：完成（DEL-01~05、DEL-UI、DEL-SAAS、BS-30~33）。
  - 审计覆盖审批/消息/删除；业务场景测试+代码审查通过；高风险人工复审（删除状态机）：完成（业务场景与独立审查记录见 `docs/test-plan.md`/`docs/review-log.md`；删除状态机人工复审经用户 2026-12-22 确认认可）。
- **结论**：M5 按已确认边界收口（不宣称 TD-286 剩余增强、全栈真实浏览器 E2E、平台运营前端已完成）；后续增强项均已在 `docs/tech-debt.md` 登记去向与复查时点，进入 M6 不再阻塞。

---

## 9. M6 — SaaS 运营与硬化

### 9.1 目标

平台可运营、可审计、可备份、可压测、可部署；校方看板/反馈可用。

### 9.2 范围

- SAAS-01 模型/检索/限流配置；密钥加密/掩码/轮换。
- SAAS-02 配置变更审批/双人确认/break-glass。
- SAAS-03 租户审核记录查询/导出；SAAS-04 平台消息；SAAS-05 租户审核开关。
- DASH-01 校方基础看板；DASH-02 反馈查看/标记/答复/简单统计。
- NFR-01 性能压测（k6）；NFR-02 安全自查；NFR-03 备份/恢复；NFR-04 隔离测试全量。
- AUD-01 审计查询/导出/WORM。
- OBS-02 Langfuse **Server 4.63.0 + Python SDK 5.0.2** 生产独立主机部署（若提供观测主机）；监控/日志。
- 部署文档、Nginx/HTTPS、资源限额、健康检查。

### 9.3 依赖

M0–M5 全部通过；生产服务器/域名/观测主机信息。

### 9.4 退出标准

- 配置变更审批/双人/break-glass 留痕；密钥不回显。
- 看板统计与 DB 一致（缓存标注）；反馈按权限/数据范围可见/标记/答复/审计。
- 审计查询/导出；WORM 校验；备份恢复演练 RPO/RTO 达标。
- k6 报告：非 AI 200 并发、AI 50 流、P95/P99/错误率/资源；发布/回滚零 5xx。
- 隔离测试全量通过；安全清单逐条结论。
- Langfuse 独立部署（如提供主机）：4.63.0 + SDK 5.0.2；OTel 映射、访问控制、脱敏、场景开关、故障隔离、v4 read API 验证。
- 部署演练通过；文档同步；代码审查通过。

### 9.5 进行中状态（2026-12-23）

- **SAAS-01A（配置中心底座 + 模型密钥管理 + 全局模型配置生效）**：已完成并合并（PR #235 → squash `e4f5b21`，2026-12-23）；独立审查首轮 0 Blocker / 2 Major / 7 Minor、复审 0 Blocker / 1 Major / 2 Minor 均不通过 → 修复后再次复审通过 0 Blocker / 0 Major（1 条非阻塞注释 Minor），本地复测核心 65 passed + 扩展 158 passed，ruff/mypy/bandit/`alembic check` 通过；PR CI 与 main push CI 全绿（迁移 `f1a3c5e7b9d1`）；分支 `feature/20261223-m6-saas-01` 已删；**不宣称 SAAS-01 完成**。
- **SAAS-01B（切块/检索/限流/配额 + 租户级覆盖）**：未开始。
- **SAAS-02（审批/双人/break-glass）**：未开始；平台运营 UI 与平台读/拒绝审计增强仍按 TD-590/TD-591/TD-155/TD-160 延后。新登记 TD-595~TD-599（VLM 暂不开放、KEK 在线轮换、候补链与 DB 配置共存、revoke 原位覆盖创建元数据、base_url 生产约束）。

---

## 10. MVP 之后（二期/三期）映射

| 阶段 | 功能 |
|---|---|
| 二期 | 个人知识库、个人课表、长期记忆、历史会话管理、任务中心/积分、基础皮肤、校园墙、心理告警人工复核、知识库定制化、技能中心、皮肤中心、公告审批、账号删除完整流程、C 端已读/举报/拉黑、版本间分块 diff |
| 三期 | MCP/SKILLS 市场、学生/教师创作中心、工具沙箱、盲盒/概率公示、词频热度榜、高级知识库定制化、租户配额成本运营计费 |

**阶段冲突待确认**：词频榜、盲盒、账号删除完整流程。公告已确认推迟。

---

## 11. 依赖与关键路径

```text
M0 基座
 └─ M1 租户/身份
     ├─ M2 组织/人员
     │   ├─ M3 知识库
     │   │   └─ M4 AI/C端
     │   └─ M5 审批/请假/消息/删除
     └─ M6 SaaS/看板/硬化（依赖 M1–M5）
```

- M3 的审批引擎基座与 M5 共用；M3 先实现 KB 类型，M5 扩展。
- M4 依赖 M3 已发布 KB；无 KB 时只能做空壳/导航。
- M5 请假依赖 M2 班主任/辅导员关系。
- M6 依赖全部功能点 DoD。

---

## 12. 里程碑 DoD

- 所有功能点通过单元/集成/业务场景/E2E（如涉及）。
- AI 功能通过 Ragas 阈值；涉及性能的里程碑有 k6 报告。
- 代码审查日志完整；无 Blocker/Major 遗留。
- 文档同步（spec/design/test-plan/rbac/state-machines）。
- 所有原子提交完成；分支状态干净。
- 里程碑汇报：范围完成度、风险、未决项、下一步。
- **技术债台账评审**：所有新增 TD 条目已登记并有处置；`已采纳` 条目进入下一里程碑或 spec/design；未处置条目不得进入下一里程碑。
- **实现前设计简报**：每个功能点/里程碑单元的 `docs/design-briefs/<ID>.md` 已完成；高风险项已经用户确认；代码与简报一致或偏离有 TD 处置。

---

## 13. 变更控制

- 新增/删除功能点：先改 spec/design/milestone，经用户确认后实施。
- 阶段冲突：在 spec 标“待确认”，不纳入当前里程碑。
- 技术替代（如 Arq→Taskiq、MinerU tier 调整）：先报告 + 兼容性/评估数据，经确认后改文档与版本锁。
- 任何“临时跳过测试/审查”的请求：拒绝；必须走门禁。

TD-503一次v7真实结果（2026-12-08）：180/180格、180逻辑/provider、0轮换/0未执行，56/60稳定、170/180格，原组37/40与111/120、新组19/20与59/60；10格request_mismatch集中于4题，默认v5保持。报告/分析td503-v7-20261208；不补跑、不以CI代替真实效果，不宣称A12/M4通过。剩余分类/覆盖/能力匹配问题归TD-494/RK-A2通用设计后续，不为失败题加关键词。

TD-504实施验证：v8 六字段 entry/结构来源/闭合 mode-result、程序匹配真实结果能力、逐项澄清及诊断 confidence `observe_only`；受影响 465 passed/1 skipped、最终增量 88 passed（重叠）、新真实双租户业务 1 passed/100.97s、Ruff/mypy 363/Bandit/alembic 通过。默认 v5 及旧报告保持，无新模型调用。

TD-504实施审查修正：安全范围复核后的当前背景/限制与支持请求组成内部执行查询，跨片段对象/版本要求不丢，两条路径不回灌外租/危险或固定兜底请求；未能安全保留上下文时澄清并失效分数。修后 114 passed/13.12s、增强业务 1 passed/77.31s 与静态通过。

TD-504第二轮 Major 修正复测：所有 `_scope_route` 保持原始 query/entry，分派前 `_execution_route` 才一次组装，后置/交错背景不再误判来源或失效错分数。完整 orchestrator 快路径/ReAct 前置/后置/交错多项、完整 mixed 净化、两次 scope 后真正失效 score 均覆盖；最终 118 passed/11.87s、增强真实业务 1 passed/67.17s，mypy 363/Ruff 全范围/受影响 Bandit 通过。原 mixed 测试片段缺本校独立归属被既有 guard 正确拒绝，已改测试片段明确本校、不改安全门禁。真实模型 0。

TD-506一次真实验证（2026-12-09，2026-12-11 随 #158 → squash `2555d90`）：240/240 完整、0 轮换/0 未执行，FAIL 71/80 三轮稳定、219/240 格；原 40 题 38/40、原 20 题 18/20、新 20 题 15/20。9 题 21 失败格主要为终止输出/范围/安全，N10 第二轮 0.9 高分语义错并牵连映射/最终计划；标签可重叠不相加。279 gold/275 预测，245 有分数合法唯一对齐 244 对 1 错，不能当整题正确率。报告 `td506-v8-v1-20261209.json` 与分析 `td506-v8-20261209.md`；真实结果独立核对 0B/0M/1Minor PASS（旧状态机械修正），默认 v5/旧输入预期 FAIL 保持，不补跑/改金标，A12/M4 未验收。下一通用整改须先分析安全/范围/终止输出根因，禁止题号/话题补丁，分数策略 TD-505 仍关闭。
