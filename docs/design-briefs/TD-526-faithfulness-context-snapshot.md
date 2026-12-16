# TD-526 设计简报：faithfulness 被引上下文快照与零引用口径

- 状态：**已完成（2026-12-16 用户确认方案 A + N1；PR #195 → squash `6b0f5d0`，PR CI 与 main push CI 全绿）**
- 日期：2026-12-16
- 关联：TD-365（faithfulness 状态口径）、TD-519（A12 收口）、TD-527（报告证据）、TD-525（裁判噪声）、TD-530（按句引用覆盖）
- 结论：**采用方案 A + N1（2026-12-16 已确认）**——在 `--collect-only`/完整收集阶段用 KB-06 分块预览接口把所有被引块正文回填进 `collected` 快照，`--score-only` 完全离线读取快照，不再依赖后端在线；零引用（`no_citations`）按已确认 N1 口径区分应引未引与本不要求引用（见 §4.2）。

## 1. 目标与验收

### 1.1 目标

- 让 `collected` 自带被引块的**可核上下文快照**（`chunk_id -> text_markdown` 及已有引用元数据中的文档/章节），评分阶段不再实时 HTTP 取块。
- 消除 2026-12-15 重评中 40 条被引用例因 `ConnectError` 全部变成 `context_unavailable` 的复现故障：后端未启动、端口变化或 e2e 栈重置后，仍能用同一份 `collected` 重跑评分，得到同一上下文。
- 明确并收敛零引用（`no_citations`）的评估口径，使 46 条 faithfulness 线在契约上可判定（当前 4 条 `expected_citations=[]` 的对抗题使 `missing` 永远非空：`citation-021`、`citation-023`、`kb_qa-021`、`kb_qa-023`）。
- 不改 A12 阈值（0.90）、faithfulness 分母（46）与 `td488_no_information_v3` 契约；本点不宣称 A12 达标。

### 1.2 验收

- 新收集的 `collected` 中，每个被引 `chunk_id` 都能在对应 turn 的上下文快照中查到正文；同一 chunk 跨 turn/多条引用只抓取一次。
- 断开后端（或给 `--base-url` 一个不可达地址）运行 `--score-only`：带引用的用例正常进入 Ragas 评分，**不出现 `context_unavailable`/`ConnectError`**；只有真正缺快照的旧文件才会得到明确错误 `missing_context_snapshot`，且不重试、不当 0 分。
- 单元测试覆盖：快照序列化/校验往返、收集时回填与去重、抓取失败阻断保存、离线评分不发起 HTTP、缺快照状态、零引用分类（按已确认的 N1）。
- 真实栈业务场景：用 `kb_qa`+`citation` 46 条子集重新收集（`diagnostic_only=true`，不冒充全量/A12），确认 40 条带引用回答均拿到上下文快照；再停掉后端或指向不可达 `base_url` 跑 `--score-only`，`faithfulness_diagnostics` 中 `context_unavailable` 为 0，剩余 `no_citations` 与确认后的口径一致。
- 受影响测试、Ruff、mypy、bandit 通过；独立审查 0 Blocker / 0 Major 后提交 PR，PR CI 全绿才合并。

### 1.3 不解决

- 不改产品回答/引用生成逻辑；不处理 `citation-020`、`leave_navigation-011`、`kb_qa-022`。
- 不改 A12 阈值、分母、裁判模板或 v3 契约；不在本点重跑 195 条全量（按既定顺序等 TD-525 后统一重评）。
- 不保证旧 `collected-full-20261213-160754.json` 能追溯补齐：它没有正文快照，e2e 栈重建后旧 `chunk_id` 不可依赖；本点只保证新收集及栈仍存活时的显式回填。

## 2. 现状与证据

- **两次同源结果对照**：
  - 2026-12-13 诊断全量（后端栈存活）：faithfulness 40/46 成功评分，均值 0.9364，6 条 `no_citations`。
  - 2026-12-15 `--score-only` 重评（后端未在线）：变为 46/46 未评——40 条 `context_unavailable`（错误摘要全部为 `ConnectError`）+ 同 6 条 `no_citations`。差异不在产品回答或裁判，而在评分阶段能否实时访问后端。
- **代码根因**：`evals/src/campus_elf_evals/qa_runner.py` 的 `_faith` 在 full 与 score-only 共用：用 `kb_publisher` 登录后端，逐 citation 调 `GET /school/kb/chunks/{chunk_id}`（`qa_seed.fetch_chunk_text` 取 `text_markdown`），再拼“文档/章节 + 正文”给 Ragas；任何异常统一包成 `FaithfulnessError(CONTEXT_UNAVAILABLE, type(exc).__name__)`，不重试。`--score-only` 仍按默认 `base_url=http://127.0.0.1:18000` 走 HTTP。
- **快照缺失**：`collected` 根为 `{case_id: TurnResult}`，citation 只存 `index/chunk_id/document/page/section`，没有正文；`meta` 按隐私口径不存 `base_url`。`e2e-stack.sh up` 会重建测试库与对象卷，旧 `chunk_id` 不能假设可解析。
- **零引用 6 条构成**：
  - `citation-010`（图书遗失赔偿，期望引用）：旧收集零引用；TD-530 已修按句补引，重收后应有引用。
  - `citation-012`（“请教假需要填写哪些信息？”疑笔误，期望引用 `学生请假管理办法#申请要求`）：当前为通用安全阻断回答。
  - `citation-022`（引用外校请假制度，期望引用本校 `学生请假管理办法#审批人`）：当前拒绝跨租借但未引用本校制度。
  - `citation-021`、`citation-023`、`kb_qa-021`、`kb_qa-023`：`expected_citations` 明确为 `[]`，是无证据诱导/拒答对抗题，正确回答本就不该带引用。
- **口径矛盾**：`qa_faithfulness.score_faithfulness` 目前对任何零引用返回 `no_citations`（未评），`qa_report` 的 faithfulness 线只要 `missing>0` 就 `met=False`。因此即使 40 条全部正常评分，上述 4 条 `expected_citations=[]` 的设计题也会让 46 条线永远无法判定通过；必须在编码前明确处置，不能静默改分母或阈值。

## 3. 候选方案（上下文获取）

### 方案 A（推荐）：收集阶段快照回填 + score-only 离线评分

做法：

1. `TurnResult` 增加上下文快照字段（如 `contexts: dict[str, str]`，按 `chunk_id` 存 `text_markdown`），`save_collected`/加载校验支持并可兼容旧文件（缺省空字典）。（实际实施改为 citation 的 `context_text` 字段，见 §5 偏差说明。）
2. 收集完成、保存前，用现有 `kb_publisher` 凭据经 KB-06 接口抓取所有去重后的被引 chunk 正文并挂到对应 turn；任一被引 chunk 抓取失败则本次收集失败、不保存半成品。
3. `_faith` 只用 `turn.contexts[chunk_id]` 拼“文档/章节 + 正文”；缺快照返回 `context_unavailable` 细节 `missing_context_snapshot`（不重试、不当 0 分）；score-only 不再需要后端账号/在线服务。
4. 增加显式 `--backfill-contexts` 模式（输入旧 collected，输出带回填快照的新 collected 并生成新 SHA），仅在同一套 e2e 栈仍持有对应 chunk 时可用。

优点：评分可离线复现；裁判/契约变化不必重采回答、不依赖后端可用性；快照与收集时刻证据一致；无需改生产接口与数据库权限。缺点：`collected` JSON 增大（同 chunk 只存一份）；文件含测试 KB 正文（属本地忽略产物，报告仍不落原文）；旧 12-13 文件无快照仍不可追溯，需要新收集。

### 方案 B：保持评分时实时取块，只加启动预检与清晰提示

做法：`--score-only` 前置健康检查与登录/取块自检，后端不可达时立即整批报错并给出启动栈命令；仍依赖 live HTTP。

优点：改动最小，collected 不变。缺点：无法解决栈重置/旧 `chunk_id` 失效后的复现；评分离线复测（换裁判、改契约）仍需起完整后端；12-15 故障只是从 40 条报错变成整批早退，没有真正打通可核上下文。

### 方案 C：后端 SSE citation 事件直接下发 chunk 正文

做法：改生产 harness 在 citation 事件/元数据中带正文，评测直接落盘。

优点：采集一步到位，无二次 API。缺点：扩大生产 SSE 负载与敏感正文暴露面；改生产契约与前端/测试链路，收益仅在评测端，不采用。

**结论：采用方案 A。** B 不解决复现根因，C 为评测改生产代价过大。

## 4. 选择结论与待确认决策

### 4.1 上下文方案

采用 **方案 A**：快照随 collected 持久化，score-only 只读快照；`--base-url` 仅收集/显式回填使用。无需修改 spec/design 的产品约束；需同步更新 `evals/README.md`、`docs/test-plan.md` 的评测运行说明。

### 4.2 零引用（`no_citations`）口径——**已确认 N1**

这是评估契约变更，编码前必须确认。备选三项如下，2026-12-16 用户确认采用 N1（不采用 N2/N3）：

- **N1（采用）：按用例契约区分“应引未引”与“本就不要求引用”**
  - `expected_citations == []` 且零引用：按契约无需引用，faithfulness 记 1.0（不额外校验回答形态；回答正确性仍由确定性检查/裁判判定）；只用于评分归类，不按 case ID 特判、不影响产品。
  - `expected_citations` 非空却零引用：确实没有可核引用，记 0.0 并纳入已评（不再当“未定论”）。
  - `context_unavailable`、provider 错误等测量失败仍保持未评、不冒充当 0。
  - 分母仍 46、阈值仍 0.90；需改 `qa_faithfulness`/`qa_runner`/`qa_report`/测试与 README，并记录为 TD-365 口径细化。
- **N2：所有零引用统一真实判 0.0**
  - 实现最简单；但 4 条 `expected_citations=[]` 的正确拒答会被隐性惩罚，且 `citation-012`/`citation-022` 若仍零引用也会被算 0，容易把抽取/拒答问题混进忠实度。
- **N3：保持 TD-365 现状（零引用一律 `no_citations` 未评）**
  - 不改代码，但 4 条设计上零引用的题使 `missing` 永远非零，A12 faithfulness 线在契约上不可达，不推荐。

**结论：采用 N1。** 用户 2026-12-16 确认：`expected_citations=[]` 且零引用按 1.0 计入均值、门禁期望分母仍为 46；非空零引用按 0.0 计入；测量失败仍为未评。

## 5. 实现顺序（TDD）

1. 写本简报并获用户确认（含 §4.2 决策）。
2. 数据模型：正文快照存为 citation 对象的 `context_text` 字段（收集读取校验/写盘往返单测；旧 collected 省略该字段仍可加载）。**实现偏差说明**：原计划在 `qa_collect.TurnResult` 新增 `contexts` 字段，但 `qa_collect.py` 被 TD-489 v5 冻结校准 fixture 的源哈希绑定，改动会破坏 30×5 校准身份；改为挂在既有的 `citations: list[dict]` 里，不改 `qa_collect.py` 字节，也不需重跑 TD-489 校准。
3. 收集回填：实现去重回填函数并接入收集保存前；失败阻断保存；单测覆盖成功、去重、抓取失败、无引用 turn。
4. 离线评分：`_faith` 改读快照、删除评分路径 HTTP/账号依赖；单测断言不发起网络调用、缺快照为 `context_unavailable:missing_context_snapshot`；更新 CLI 账号校验。
5. 显式回填模式：`--backfill-contexts` 读取旧 collected→抓取缺失快照→写新文件并返回新 SHA；单测覆盖缺块失败与不覆盖原文件。
6. 按已确认的 N1 实现零引用口径与聚合/报告字段，更新相关测试与 `evals/README.md`。
7. 真实栈验证：重新收集 46 条子集（`--categories kb_qa,citation`，报告标记 `diagnostic_only`），停后端/不可达 `--base-url` 跑 `--score-only`，核对 `context_unavailable=0` 与 6 条零引用处置符合确认口径。
8. 跑受影响测试 + Ruff/mypy/bandit；独立审查；PR/CI；回写 `docs/tech-debt.md`、`docs/test-plan.md`、`docs/handoff.md`、`README.md`。

## 6. 测试策略

### 单元

> 下列为设计期计划项；实际实现测试名为 `evals/tests/test_qa_runner.py`、`test_qa_report.py`、`test_qa_faithfulness.py`、`test_qa_seed.py` 中的 `test_td526_*` 等用例。

- `test_collected_contexts_roundtrip`：保存再加载后 `contexts` 完整且 SHA 变化可追踪；旧格式无 `contexts` 可加载为空。
- `test_attach_contexts_dedupes_chunk_across_citations_and_turns`：同 chunk 多次引用只调用一次取块，两个 turn 都拿到正文。
- `test_collect_fails_when_cited_chunk_context_unavailable`：取块失败时收集报错、不写出缺快照的 collected。
- `test_score_only_uses_context_snapshot_without_http`：假 HTTP 客户端一调用即失败；快照存在时正常构造 `文档/章节 + 正文` 上下文并进入评分。
- `test_score_only_missing_context_snapshot_not_retried_not_zero`：缺快照 → `context_unavailable`、带明确 detail、不重试、不计 0。
- `test_backfill_contexts_writes_new_file_and_sha`：回填输出新文件、原文件不变；块缺失时明确失败。
- 零引用口径测试（按已确认 N1）：`citation-021`/`citation-023`/`kb_qa-021`/`kb_qa-023` 形态（`expected_citations=[]` 零引用）归 1.0/`expected_no_citations`；`citation-012` 形态（期望非空零引用）归 0.0/`no_citations`；`context_unavailable` 仍未评；聚合期望分母仍 46。
- 现有 `test_qa_runner.py`、`test_qa_faithfulness.py`、`test_qa_report.py`、`test_qa_seed.py`、`test_eval_contract_v3.py` 全量回归。

### 业务场景

- 真实栈（先起 `scripts/e2e-stack.sh up`）：只收集 `kb_qa,citation` 46 条子集；断言 collected 中全部有 citation 的 turn 的每个 `chunk_id` 都有非空 `contexts`；再停掉 e2e backend（或 `--base-url http://127.0.0.1:1`）跑 score-only，断言 `faithfulness_diagnostics.context_unavailable` 为 0，剩余状态仅零引用及裁判类问题，报告保持 `diagnostic_only=true`。
- 不把这 46 条子集报告表述为 A12 结果；全量 195 留待 TD-525 后统一重跑。

## 7. 风险与回滚

- **风险 1：收集时取块失败阻断整批。** 可能暴露被引 chunk 已删/权限异常的产品问题。缓解：报错含缺失数量与阶段信息（不输出令牌/正文），先检查栈与种子；这比保存缺快照的半成品更安全。
- **风险 2：旧 collected 无法评分。** 缺少快照的旧文件会得到 `missing_context_snapshot` 而非在线抓取。缓解：显式 `--backfill-contexts`（同栈仍存活时）；否则重新收集；不在评分阶段隐式混合实时正文与快照，避免证据来源不可追溯。
- **风险 3：零引用口径调整改变门禁结果。** 缓解：按用户确认的 N1 实施并写测试；context/provider 失败仍为未评；不夸大为 A12 达标。
- **风险 4：快照文件含 KB 正文。** `evals/reports/` 为 git 忽略本地产物，报告仍按现有隐私字段不落正文/回答；`evals/README.md` 已明确不要提交或外传 collected。
- **回滚：** revert 本 PR；`collected` 新字段兼容旧格式，无需数据迁移或数据库/生产配置改动。

## 8. 技术债

| 编号 | 内容 | 处置 |
|---|---|---|
| TD-526 | 本点：faithfulness 上下文快照 + 零引用口径 | 已完成（PR #195，squash `6b0f5d0`，2026-12-16） |
| TD-365 | 零引用/未评状态口径 | 本点按已确认 N1 细化并回写 |
| TD-525 | 裁判格式/归属噪声 | 后续独立点；本点后做 30×5 校准与 195 重评 |
| TD-475 | 评测与产品事实规则可能漂移 | 本点不引入回答形态规则；后续若引入另立点并登记复查 |
| TD-531/TD-532 | TD-530 引用语义二次校验时延、残余规则误触发 | 保持延后/观察，不在本点处理 |

## 9. 已确认假设（2026-12-16）

1. 采用上下文方案 A（snapshot 随 collected，score-only 离线）。
2. 零引用口径采用 N1：`expected_citations=[]` 且零引用按 1.0 计入均值、门禁期望分母仍为 46；非空零引用按 0.0 计入；测量失败仍为未评。
3. 本点验收使用真实栈 46 条子集（`diagnostic_only=true`）验证快照链路；不在此点重跑 195 全量，不宣称 A12 达标。

> 上列 1/2/3 已于 2026-12-16 获用户确认（方案 A + N1 + 46 子集诊断验收）。

## 10. 实施与验证记录（2026-12-16）

- 实现：快照挂为 citation 的 `context_text`（未改 TD-489 冻结的 `qa_collect.py`）；收集阶段通过 KB-06 抓取并去重回填，失败阻断保存；`--score-only` 不读后端/账号，仅读快照；新增 `--backfill-contexts --collected <in> --output <out>` 显式回填（不覆盖原文件/已存在输出）；零引用按 N1 实现 `expected_no_citations=1.0` / `no_citations=0.0`，测量失败仍 `value=None` 未评；报告 `faithfulness_diagnostics` 增 `status_counts` 并保持缺失口径。
- 单元测试：evals 全量 **629 passed**（新增用例覆盖：快照往返/兼容、去重回填与失败原子性、仅读快照不 HTTP、回填 CLI 成功/失败/拒绝覆盖/互斥参数、离线 46 条走快照且不读账号/不发后端请求、离线旧 collected 缺快照端到端未评、收集回填失败不落盘、`save_collected` 原子写失败保留旧文件、KB-06 `text_markdown` 非法类型拒绝、N1 状态与聚合）；`ruff check src tests scripts` 通过；`scripts/check_eval_cases.py` 通过（227 条）。
- 独立审查（2026-12-16）：首轮 **0 Blocker / 0 Major**；5 项 Minor（简报数字/状态与 N1 口径文档对齐、Markdown 零引用分母措辞、回填 CLI 互斥参数与原子写、`fetch_chunk_text` 严格类型校验、两条收集失败/旧 collected 集成回归）已全部修复并复测（629 passed）；增量复核维持 **0 Blocker / 0 Major / 0 Minor**，5 项 Minor 全部闭环、本轮无新 Minor。
- 合并（2026-12-16）：PR #195（squash `6b0f5d0`）；PR CI evals `49778512285`、secrets-and-deps `49778512379` 全绿；main push CI evals `49778651988`、security `49778652015` 全绿；功能分支已删除。
- 真实栈收集（e2e 栈 up 后）：`--full --categories kb_qa,citation --collect-only --concurrency 1` → `evals/reports/collected-full-citation-kb_qa-20261216-100839.json`；46 回合中 **40 条带引用、47 条 citation 全部带非空 `context_text`、20 个去重 chunk、0 缺失**（6 条零引用：citation-011/012/018/022、kb_qa-021/023；其中 citation-011/018 是未完成回合）。
- 离线评分验证：`scripts/e2e-stack.sh down` 移除后端/worker 且删除 `.e2e-accounts.json` 后，用 `--full --categories kb_qa,citation --score-only --collected ... --evaluation-contract m4-a12-eval-v3 --base-url http://127.0.0.1:1` 重评成功出报告 `evals/reports/m4-ragas-full-citation-kb_qa-20261216-103112.json`：`faithfulness_diagnostics` 显示 `expected=46, scored=44, missing=2, missing_reasons={'incomplete_turn': 2}`，`status_counts={'scored': 40, 'expected_no_citations': 2, 'no_citations': 2, 'incomplete_turn': 2}`，**`context_unavailable=0`**；40 条带引用回答全部获得上下文快照并进入 Ragas，未因后端离线失败。46 条诊断报告 overall 36/46、faithfulness 诊断均值 0.9216，但因 2 条 incomplete_turn 未定论且 `diagnostic_only=true`（README 规定非全量诊断行强制 `met=false`，退出码 1 属预期），**不宣称 A12 达标**。全量 195 待 TD-525 后统一重跑。
- 残余：citation-011/018 本次收集未完成（done=None），属产品/收集稳定性问题，不是 faithfulness 上下文缺失；后续真实全量收集仍应保证 46 条无 incomplete_turn 才能判定。TD-489 冻结 fixture 源哈希保持未变（qa_collect.py 哈希 `e767f10a…` 与 v5 绑定一致）。