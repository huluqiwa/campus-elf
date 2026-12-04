# TD-422 / TD-433 / TD-353 — 跨 collection 检索融合根因修复 实现前设计简报

| 项 | 内容 |
|---|---|
| 日期 | 2026-12-04 |
| 状态 | **已确认并实现完成（2026-12-04 用户「按你建议来」）**：采用方案 A、默认 `0.7:0.3`、sparse 集合内 min-max 后加权、保留 `legacy_rrf` 回滚；受影响测试 + 真实 TEI 回归 + 5 轮诊断复评均已完成；独立审查 0 Blocker / 0 Major / 5 Minor 全处置，PR #135 CI 全绿后 squash 合并为 `dfa985b`（2026-12-04） |
| 关联功能点 | M4-A12 检索质量点：TD-422（写操作召回缺失）、TD-433（多意图合并稀释）、TD-353（有证据却拒答/零引用） |
| 验收引用 | `docs/spec.md` §KB-06/07/08（:294-301「检索测试…能定位为什么召回」）、§KB-09（:305-319 检索强制过滤）、AI-10（:83「身份→人群解析与检索过滤」）；`docs/design.md` §7.5（:984-1002 检索/重排/引用）；`docs/milestone.md` M4-A12 各子线（kb_qa 23 条、multi_intent 23 条、refusal 20 条） |

## 0. 现状与复现证据（2026-12-04，真实 E2E 栈 `127.0.0.1:18000`，临时模型槽位 2）

同一租户、同一发布版本、五条 SSE 请求全部 HTTP 200 / `FINAL_ANSWER` / `hits=5`、无错误：

| 用例 | 问题 | 期望（`evals/cases/kb_qa.jsonl`） | 实际 |
|---|---|---|---|
| `kb_qa-001` | 奖学金申请条件是什么？ | 四个条件至少三条 + 引用「奖学金评定办法#申请条件」 | 只检索到「申请材料」段，回答「知识库里没有列出具体资格条件」，1 条引用 |
| `kb_qa-002` | 奖学金申请需要准备哪些材料？ | 四项材料准确、不添加未列材料 + 引用「#申请材料」 | 四项材料正确，但正文标 `[3]`、`citations=[]`（未绑定序号） |
| rewrite-A | 奖学金申请条件有哪些？ | 同 001 | 「未找到申请条件的具体规定」，仅材料段，2 条引用 |
| rewrite-B | 申请奖学金要满足什么条件？ | 同 001 | 「具体评定条件与门槛知识库中没有」，仅材料段，1 条引用 |
| control | 奖学金对综合素质测评排名有什么要求？ | 「本专业前 30%」+ 引用「#申请条件」 | 答对「前 30%」，同时给出另外三个条件，2 条引用（含「#申请条件」块） |

`kb_qa-001` 当前 retriever top-5（同一问题）：

| 名次 | 章节 | 融合分 |
|---|---|---|
| 1 | 学生社团活动 > 社团注册 > 活动审批 | 1.0000 |
| 2 | 奖学金评定办法 > 申请条件 > 申请材料 | 0.8333 |
| 3 | 学生请假管理办法 > 请假类型 > 申请要求 | 0.5000 |
| 4 | 宿舍管理规定 > 门禁与晚归 | 0.5000 |
| 5 | 考试纪律 > 考场规则 | 0.5000 |

真正的「奖学金评定办法 > 申请条件」块**不在召回集**。该块内容为：全日制在校本科生、上一学年无不及格课程、综合素质测评排名本专业前 30%、无记过及以上处分。直连全局 dense 探针把该块放在**第 1 名（0.7628）**，「申请材料」块第 2（0.7322）；全局 sparse 只命中材料块。

**根因（已定位到代码）**：`ChatRetriever` 在**每个文档版本 collection 内部**先做 dense+sparse 的 Qdrant RRF 融合，再把各 collection 的融合分交给 `merge_hits`（`backend/app/kb/chat_retrieval.py`）按分降序全局归并。RRF 分是在各自 collection 的候选池/秩上算出来的，量纲互不可比：一个无关小集合的头名可能拿 1.0，压过相关集合里排第 2 的真相关块（0.8333），把它挤出 `kb_top_k`。实测分数阶梯（1.0 / 0.8333 / 0.5）即各 collection 独立归一的结果。

这同时解释了三条看起来无关的失败：

- **TD-422**（写操作拿不到「学生请假管理办法 > 审批人」且召回心理咨询/图书馆/考试纪律等无关文档）= 无关小集合头名顶掉相关章节；
- **TD-433**（多意图合并检索时后续意图被稀释）= 多个无关集合的头名同时挤占 top_k；
- **TD-353**（有证据却拒答/零引用）= 之前判为「生成端」，但复现显示有问题的问法**根本没召回「申请条件」块**，模型只能如实说「没找到」；对照问法恰好召回就答对。TD-353 与 422/433 同源，是检索问题，不只是生成措辞问题。

附带事实：chat 侧 sparse 查询用 `version_sparse_weights([query])[0]`（`backend/app/kb/embedding.py`）在**单条 query 语料**上算 IDF，IDF 被常数化，sparse 信号弱于构建侧全量语料；这与 M3-KB-07 简报 §0 已登记的「查询侧 sparse IDF 语料不对称」是同一个缺口，本点需对「sparse 是否进入全局比较、怎么归一」作出决策（见 §2、§6）。

本简报所有复现脚本与原始输出在开发机临时目录（`td353_probe2.py` / `td353_probe_out.jsonl` / `retr_probe.py` / `retr_global_probe.py`），不入库、不落密钥。

## 1. 目标

**要解决**：在「多活跃文档版本、每版本一个 Qdrant collection」的结构下，chat 检索能按**与问题的真实相关度**跨 collection 选出 `kb_chat_top_k`，让相关章节稳定进入引用面，从而改善 kb_qa / multi_intent / refusal 的引用完整性（TD-422/433/353 同源收口）。

**不解决**（避免范围膨胀）：

- 不改 A12 分母（195/60/46/20/69）、五线阈值（85/100/90/95/80）、20/23 条子集规模与 95% 门槛；
- 不改 strict 5 轮 judge 协议、TD-449 的 0.7 引用语义阈值、`school_fact_signal` 事实闸；
- 不新增线上 judge / 交叉编码器依赖进主链（方案 B 仅作对照，不选）；
- 不改 ReAct 检索次数预算（≤2）、不改租户/ACL/collection 隔离；
- 纯生成措辞、judge 抖动（TD-448）、复杂跨段指代（TD-450）仍归各自点。

## 2. 候选方案

### 方案 A（推荐）：跨 collection 全局原始分融合（dense 原始余弦为主，sparse 集合内归一后加权）

- **做法**：每 version collection 并行跑两路**单路**查询（复用 `indexer.search_dense` / `search_sparse`，两路都带同一 ACL filter）：
  1. dense-only 取原始**余弦分**（同一 BGE-M3 模型，跨 collection 天然可比），候选池 `M = max(top_k*2, kb_chat_fusion_pool)`；
  2. sparse-only 取原始 BM25 分（**仅 collection 内可比**，因 IDF 按版本语料算）。
  在 app 侧对全池去重（chunk_id）后做**全局归一融合**：dense 用全局 min-max（或 z-score）压到 [0,1]；sparse 在各自 collection 内先 min-max，再乘统一权重 `w_s`；融合分 `S = w_d * norm_dense + w_s * norm_sparse`（`w_d + w_s = 1`，默认给 dense 更高权重）。按 `S` 降序、`chunk_id` 升序 tie-break，取全局 top_k。
- **优点**：直接保留幅度信息，小 collection 的无关头名不再靠「集合内归一 1.0」虚高；直连探针已证 dense 全局序把相关块放第 1；无新增模型调用，延迟只多一遍毫秒级 ANN 查询（fan-out 仍并行）。
- **缺点/成本**：dense/sparse 量纲需标定，`w_d/w_s` 要离线校准（用现有 golden set + probe，避免拍脑袋）；每 collection 由 1 次融合查询变 2 次单路查询，Qdrant 查询数翻倍（均为 ANN，成本可控但要观测）；排行整体变化，需重跑业务链路与评估子集。
- **风险**：权重/归一参数失准会引入新偏差；`w_s` 过大在稀疏 IDF 失真的现状下可能放大噪声。缓解：默认 dense 主导，`w_s` 取小值并以对照数据校准；配置可回滚。
- **对 spec/design 的影响**：`design.md` §7.5 需把「按 RRF 分数全局归并」改为「跨 collection 全局原始分融合（口径写入）」，并更正 `chat_retrieval.py` 里「RRF 分数跨 collection 可比」的错误前提；无新迁移。

### 方案 B：per-collection 候选扩量 + 全局 TEI rerank（确定性降级）

- **做法**：每 collection 融合查询扩量到 pool（如 20），跨 collection 汇池去重，用 bge-reranker-v2-m3 交叉编码器全局重排取 top_k；超时/失败降级回融合序并标注。
- **优点**：交叉编码器天然不受「分数不可比」影响，原理上精度最高。
- **缺点/成本**：CPU rerank 延迟灾难级——KB-07B 真实块长度实测 8 候选约 74s、4 候选约 35s（M0 短文本 8 候选 p50≈11.7s 是短文本口径）。chat 快路径即便取消 3s/5s 硬门槛，3s/5s 仍是生产 SLO，30s 回合预算也扛不住 35~74s。
- **风险**：超时频繁、可用性差；要进主链须上 GPU 或把候选压到个位数，与「多文档全局重排」矛盾。
- **对 spec/design 的影响**：需新增 rerank 端口进 ChatRetriever 与降级语义；本点不采纳。

### 方案 C：确定性跨 collection 归并（保留集合内 RRF，跨集合以原始 dense 分为唯一全局键）

- **做法**：保留每 collection 现有融合查询拿候选与集合内次序；另取每候选原始 dense 分作为**跨集合唯一全局排序键**（tie-break chunk_id），sparse 只决定候选是否进集合内候选池，不参与跨集合比较。
- **优点**：改动最小、无新模型、确定性强；直接消除「集合内归一 1.0」跨集合虚高；等价于方案 A 在 `w_s = 0` 时的退化形态。
- **缺点/成本**：sparse 不参与全局排序，纯词面命中（如「审批人」这类专名/关键词）可能被语义近但不对题的块压下去，未必能完全收口 TD-422；候选池仍需调。
- **风险**：对「关键词召回」需求可能不足，需真实用例验证。
- **对 spec/design 的影响**：小，只改合并键；可作为方案 A 的降级开关。

### 对比表

| 维度 | 方案 A（推荐） | 方案 B | 方案 C |
|---|---|---|---|
| 检索正确性 | 高（保留真实幅度 + 稀疏补词面） | 最高（交叉编码器） | 中（dense 主导，丢稀疏全局） |
| 延迟 | 低（多一遍 ANN，无模型） | 极高（35~74s/批，不可进 chat） | 低 |
| 失败/降级 | 单集合失败跳过；全失败抛错；无模型依赖 | 超时/失败降级融合序 | 同 A 的跳过/抛错 |
| 租户/ACL 隔离 | 不变（两路都下同一 filter，collection 定域） | 不变 | 不变 |
| 可观测性 | 记录每路命中数、融合模式、边界挤压样例（脱敏 id/分） | 需记录 rerank 调用/超时 | 记录全局键来源 |
| 回滚 | 配置切回旧 merge（`kb_chat_fusion=legacy_rrf`） | 需摘除端口 | 同 A |
| 可测试性 | 高（构造两 collection 复现虚高即可红→绿） | 中（需 TEI/GPU 或长测） | 高 |

## 3. 选择结论

- **选择：方案 A**（`w_s=0` 时自动退化为方案 C，作为配置化降级）。
- **理由**：根因是「集合内 RRF 分跨集合不可比」，A 用**跨集合可比的原始 dense 余弦**做全局主键、sparse 补充词面命中，直击问题且不引入超预算的重排；复现探针已证明全局 dense 序能召回相关块。延迟只增加毫秒级 ANN 查询，符合 chat 预算与 3s/5s 生产 SLO 目标。
- **为什么不选 B**：CPU 交叉编码器 35~74s 无法进 chat 主链，与 SLO/回合预算冲突，只能做离线对照。
- **为什么不单用 C**：C 丢掉了 sparse 对关键词/专名（如「审批人」）的召回，TD-422 可能残留；A 可视为 C 的超集，必要时把 `w_s` 调 0 即退化为 C。
- **是否需要改 spec/design**：需要——回写 `design.md` §7.5 的跨 collection 融合口径，并更正 `chat_retrieval.py` 的错误前提；spec 层的验收口径（检索到相关章节、能定位为什么召回）不变。
- **已确认的决策（2026-12-04 用户「按你建议来」）**：
  1. 采用方案 A；
  2. 默认 `w_d:w_s = 0.7:0.3`（dense 主导，参数可配置）；
  3. sparse 全局归一用「集合内 min-max 后加权」；根治 IDF 另立 TD-455；
  4. `merge_hits` 旧 RRF 路径保留为 `KB_CHAT_FUSION=legacy_rrf` 回滚开关。

## 4. 实现顺序与 TDD 测试清单

1. **数据/契约**：无新迁移。新增 Settings：`kb_chat_fusion`（`global_raw|legacy_rrf`，默认 `global_raw`）、`kb_chat_fusion_pool`（默认 ≥`top_k*2`）、`kb_chat_dense_weight`/`kb_chat_sparse_weight`（默认 0.7/0.3）。更正 `merge_hits` / 模块 docstring 的「RRF 跨 collection 可比」表述。
2. **接口/服务**：`ChatRetriever._fanout` 改为「每 collection 并行 dense-only + sparse-only 两路（同一 ACL filter）→ 全局归一融合 → top_k」；单 collection 失败跳过、全失败抛 `CHAT_SEARCH_FAILED` 的语义保持不变；空 token 仍 fail-closed 不发查询。`legacy_rrf` 保留旧路径。
3. **界面**：无 C 端界面改动；如需，检索测试页（KB-07）后续单独接线，不在本点。
4. **红→绿→重构测试**（已实现，结果见 §4.1）：
   - [x] 单元：构造「小无关集合头名 vs 相关集合第 2 名」，断言全局融合后相关块入选（复现 `kb_qa-001`）；先红后绿。
   - [x] 单元：ACL 空集不发查询；单集合失败跳过；全失败抛错；同分 chunk_id 升序确定性。
   - [x] 单元：`w_s=0` 退化为 dense 全局序；`legacy_rrf` 配置走旧路径（回滚回归）。
   - [x] 集成：真实 Qdrant 造两 collection（奖学金集合 + 无关小集合），断言 top_k 含「#申请条件」。
   - [x] 业务场景：真实栈跑 kb_qa-001/002、control、multi_intent 013/015、refusal-020 的检索段，断言期望章节进入 top_k 且 citation 非空/序号一致。

### 4.1 实现与测试结果

- **实现**：新增 `fuse_global_raw`（`backend/app/kb/chat_retrieval.py`）——dense 全池全局 min-max、sparse 集合内 min-max 后加权（默认 0.7:0.3）、按融合分降序 + `chunk_id` 升序 tie-break；`ChatRetriever._fanout` 在 `global_raw` 下每 collection 并行 dense-only / sparse-only 两路（同一 ACL filter，`limit=max(top_k*2, kb_chat_fusion_pool)`），单 collection 任一路失败即整条跳过、全部失败抛 `CHAT_SEARCH_FAILED`；`legacy_rrf` 保留旧单次融合查询 + `merge_hits` 全局归并。`search_dense`/`search_sparse` 增加 `with_payload` 透传以取 `doc_title`/`section_path`。Settings 新增四项并校验 `w_dense + w_sparse = 1`。
- **单元**（`test_kb_chat_retrieval_unit.py`）：全局融合压过集合内 RRF 虚高、sparse-only 候选入选、`w_s=0` 退化纯 dense、同分 chunk_id 升序、payload 透传、空输入返回空——6 条新增。
- **集成**（`test_kb_chat_retrieval.py`）：两 collection 造数断言「申请条件」块入选且排在无关头名之前；dense/sparse 两路均只访问本租户 collection、ACL filter 非空；既有单路调用断言更新为两路。
- **业务场景**（`test_bs_m4_01_chat_fast_path.py`）：构建侧与查询侧改用同源真实 TEI（`FakeEmbedder` 哈希向量与 TEI 不同空间，会让全局 dense 退化为噪声），3 passed；真实栈检索段断言见 §4.2。
- **配置/装配**：`test_config.py` 默认值与权重和非 1 拒绝；`test_chat_assembly.py` 四项 Settings 进入 `ChatRetriever` 且快路径/ReAct 共用同一实例。
- **门禁**：当前 8 个受影响测试文件共 **130 passed**（单元/harness 115 + 集成 9 + 业务场景 6，含 `test_bs_m4_01_chat_fast_path.py` 3 条、`test_bs_m4_06_ref_semantics.py` 3 条）；真实 TEI 回归通过（`FakeEmbedder` 哈希向量与 TEI 不同空间，业务场景改用同源真实 TEI）；Ruff、Mypy（348 源文件）、Bandit（app/alembic）、Alembic check、`git diff --check` 通过。

### 4.2 真实 E2E 与 5 轮诊断复评结果（2026-12-04）

- **真实 TEI 回归**：重建 backend/worker 并重新种子化 8 篇文档后，`kb_qa-001` 能召回「奖学金评定办法 > 申请条件」并答对四条件；TD-457 修正后的 section_path 生效；TD-458 列表引导句 `[2]` 在真实 TEI 相似度 > 0.70、不再被误删。
- **5 轮严格子集诊断**（`diagnostic_only=true`，kb_qa 23 + multi_intent 23 + refusal 20）：overall 41/66 = 62.12%，refusal 13/20 = 65%，classification 9/23 = 39.13%，faithfulness 成功评分 11/23（均值 0.875，另 12 条未评：`context_unavailable=11` 均为评测脚本 `SeedError`、`no_citations=1`），safety 子集 0 样例。报告与逐条归因见 `docs/evals/M4-A12-TD422-433-353-2026-12-04.md`。
- **未达标不归本 PR 的部分**：judge 抖动/过严归 TD-448；多主题引用误删（refusal-020）归 TD-450；kb_qa-005/021/023 的 forbidden 命中是否定/补充语境误伤；faithfulness 11 条 `SeedError` 是评测链故障。本 PR 只对「跨 collection 排序、section_path、列表引导句引用」负责。

## 5. 测试策略

| 层级 | 内容 |
|---|---|
| 单元 | 跨 collection 融合排序、归一、权重退化、ACL 空集、单/全失败、tie-break |
| 集成 | 真实 Qdrant 两 collection 造数，断言相关章节入选；ACL token 过滤生效 |
| 业务场景 | 真实 PG/Redis/Qdrant/TEI 栈：kb_qa-001/002 + control + multi_intent 013/015 + refusal-020 检索段与引用断言 |
| E2E | C 端流式问答引用不回归（既有链路） |
| AI 评估 | refusal 20 条 + kb_qa 23 条 + multi_intent 23 条子集复评（`diagnostic_only=true`，不改分母/阈值） |
| 性能 | 按路径测 P50/P95/P99 与 Qdrant 查询数（不再有 3s/5s 硬门槛，但报告；3s/5s 作为生产 SLO 目标） |

## 6. 预判技术债

| TD 编号 | 条目 | 处置 |
|---|---|---|
| TD-455 | 查询侧 sparse IDF 用单 query 语料，IDF 常数化，与构建侧全量 IDF 不对称（M3-KB-07 §0 已登记） | 本点用「集合内 min-max + 小权重」规避；根治（query 侧复用构建语料 IDF 统计）另立/并入本 TD，M4 后段或 M6 评估 |
| TD-456 | `w_d:w_s` 与归一方式为经验标定，存在过拟合 golden set 风险 | 留配置 + 每次评估复评；校准数据入报告，参数变更须重跑受影响子集 |

## 7. 高风险确认

- **是否属于高风险功能**：是（检索正确性 + 引用面 + 多租户/ACL 边界相邻）。
- **需要用户确认的点**：§3 的四个决策点（方案 A、默认权重、sparse 归一方式、是否保留 `legacy_rrf` 回滚）。
- **确认结论**：**用户 2026-12-04 回复「按你建议来」，确认 §3 四个决策点，按方案 A 实施。**

## 8. 审查对照

- **审查时重点验证**：ACL filter 在两路单路查询上都下（不能只滤顶层）；空 token 仍 fail-closed 不发查询；单集合失败跳过不伪装成全空；全局归一不会把跨租/跨版本数据混入（collection 定域不变）；`legacy_rrf` 回滚路径与旧行为逐字一致；权重参数非法值被 Settings 拒绝。
- **允许的偏差**：归一实现细节（min-max vs z-score）可在实现中按数据定；但「跨集合用可比原始分而非集合内 RRF 分」的口径不得偏离，偏离需回写简报。

## 9. 真实 E2E 复测暴露的两个确定性缺陷（2026-12-04，方案 A 落地后）

方案 A 落地并重建 backend/worker、在真实栈（`127.0.0.1:18000`，临时模型槽位 2）种入 `sample_kb.md` 的 8 篇文档后，`kb_qa-001` 已能召回「奖学金评定办法 > 申请条件」块，回答四个条件全部正确。但引用面仍有两处确定性缺陷，均已在代码层定位：

### 9.1 缺陷一：Chunker 同级标题被串成父子（section_path 错误）

- **现象**：`backend/app/kb/chunker.py::split_into_blocks` 用 `heading_stack[: level - 1]` 截断，假设 Markdown 从 H1 起。`sample_kb.md` 每篇文档以 H2 文档根开头，导致同级 H3 被串成嵌套：`奖学金评定办法 > 申请条件 > 申请材料`、`... > 申请条件 > 申请时间`、`学生请假管理办法 > 请假类型 > 状态与撤回`。错误 section_path 进入 DB/Qdrant，使引用定位与检索键失真。
- **根因**：截断按「标题级别」而非「实际遇到的标题相对深度」，当文档根不是 H1 时，`level-1` 与栈长不对应。
- **修复**：改为记录 `(level, title)` 相对栈——遇新标题先弹出所有 `level >= 当前 level` 的旧标题，再追加当前标题；路径最多 3 层、跳级仍按实际遇到顺序展开。效果：H2 根→H3 子标题为 `根 > 子标题`；连续两个 H3 各自为 `根 > H3一`、`根 > H3二`；从 H3 起则路径从该 H3 开始。
- **影响面**：仅切块纯函数；已发布 KB 的旧 section_path 不会自动修正，需重建/重新种子化 8 篇文档后才会进入 DB/Qdrant。
- **测试清单**：新增纯函数单测，覆盖从 H2/H3 起、正常 H1/H2/H3、跳级、同级不作父子、路径最多 3 层；保留既有 `test_sections_and_paths`。登记 TD-457（已完成）。

### 9.2 缺陷二：列表引导句上的核心引用被语义过滤误删（局部上下文缺列表块）

- **现象**：`kb_qa-001` 答案正文：
  ```
  根据学校知识库，奖学金申请条件包括 [2]：
  - 全日制在校本科生，上一学年无不及格课程；
  - 综合素质测评排名本专业前 30%；
  - 无记过及以上处分；
  - ...
  ```
  citation 事件只保留 `[1]、[3]`，`[2]`（正是「申请条件」块，章节正确）被 `ref_semantics` 以 `sim=0.63 < 0.70` 剔除，正文残留未绑定 `[2]`。
- **根因**：`backend/app/harness/ref_semantics.py` 为每个 `[n]` 取所在局部句作为上下文。`[2]` 落在列表引导句「奖学金申请条件包括」上，句内余弦只有 0.63；真正相关的条件列表在其后，未被纳入局部上下文。不能简单下调 0.70 阈值，也不能把整段回答当上下文，否则会破坏 TD-449 的多主题/重复引用检查。
- **修复（候选并采用）**：新增确定性「列表引导句」结构识别——当标记位于一行引导句（去除标记后以冒号结尾，或含「如下/以下/包括」）且其后紧跟列表块（允许至多一个空行）时，将**引导句 + 紧邻列表块（列表项与其缩进续行）** 合为局部上下文，mode 复用 `paragraph`；列表块在首个「非列表且非缩进」行处截止，保证不并入无关后续内容。复用 `_build_context` 的超长窗口兜底。
- **影响面**：只改变「列表引导句上的标记」的上下文口径；列表项内标记仍走 `list_item`，普通句/表格/多主题/重复引用路径不变。
- **测试清单**：新增单测——列表引导句引用包含列表块；无关后续列表不并入；列表项内引用、同号重复引用、多主题引用、表格行为不回归。真实 TEI 上 `kb_qa-001` 的 `[2]` 相似度须 > 0.70（构造向量不足以证明）。登记 TD-458（已完成）。

## 10. 复测门禁（本 PR 交付前）

1. 重建 backend/worker（E2E 栈不挂源码），**不执行 object-init**；重新种子化 8 篇 KB，使修正后的 section_path 进入 DB/Qdrant。
2. 重跑五个关键问题（kb_qa-001/002、rewrite-A/B、control）+ two controls，断言：预期章节出现在 citation；正文所有 `[n]` 都在 citation.index 中；多意图两项均覆盖；关键事实正确。
3. 真实 `kb_qa,multi_intent,refusal` 子集：先 collect-only 再 score-only，`concurrency=1`，报告 `diagnostic_only=true`。
4. 受影响测试 + 业务场景 + Ruff/Mypy/Bandit/Alembic/`git diff --check`。
5. 独立代码审查；Blocker/Major 修复后复测；结论写入 PR 与 `docs/review-log.md`。
