# M4-A12 TD-450 — 复杂 claim–evidence 离线校准实现前设计简报

> 对应规则：`AGENTS.md` §1/§5/§6/§10/§11。状态：**已合并（2026-12-04，PR #137 → squash `eb8613d`，分支已删，PR/main CI 全绿）；实现已交付但未接主链、TD-450 未验收，A12/M4 未达标。**
> 背景：TD-449 已把引用校验从整段答案缩到局部上下文，但真实 `refusal-020` 仍出现 `ref_semantics checked=5 removed=4`。当前 BGE-M3 独立嵌入余弦无法稳定处理跨段远指代、复杂否定、部分支持和多跳 claim–evidence 关系。

## 1. 目标与验收

### 1.1 目标

交付一套可重复执行的离线校准工具，对同一批带人工标签的 claim–evidence 样本比较：

1. 当前 BGE-M3 独立嵌入余弦基线（生产阈值 `0.7`）。
2. `bge-reranker-v2-m3` 交叉编码分数。
3. `.env` 中 `TEMP_*` 临时模型的结构化 claim verifier。

输出逐样本预测、三类混淆矩阵、分类别质量、五次重复稳定性、延迟和故障统计，为后续是否把任一方案接入聊天主链提供证据。

本功能点**只交付离线工具、版本化样本契约和校准报告**。聊天快路径、ReAct、`ref_semantics` 判据、`0.7` 阈值、TD-446 确定性门禁和 95% refusal 门槛均不变。

### 1.2 依据

- `docs/spec.md` AI-04：引用必须真实、属于当前租户/版本并与答案相关。
- `docs/design.md` §7.5：当前引用语义校验使用 BGE-M3 余弦，阈值 `0.7`；reranker 属于检索诊断侧能力。
- `docs/tech-debt.md` TD-450：复杂 claim–evidence 关系是 TD-449 后的残余根因，要求先离线对比 reranker 或独立 claim verifier。
- `docs/evals/M4-A12-refusal-2026-12-02-TD449.md`：`refusal-020` 的正文标 `[1]`–`[5]`，最终只保留 `[5]`；TD-446 正确拦截 `[1]`–`[4]`。
- CPU TEI 实测：4 候选约 35 秒、8 候选约 74 秒，因此 reranker 当前不能默认进入聊天主链。

### 1.3 验收编号

- **TD450-A1**：版本化 JSONL 样本契约只接受 `supported`、`unsupported`、`insufficient` 三类人工金标；重复键、未知字段、未知类别、空 claim/evidence 和重复样本 ID 必须显式失败。
- **TD450-A2**：样本类别至少覆盖直接支持、多主题、无关、实体错误、时间错误、否定方向错误、部分支持、跨段指代、多跳支持、重复引用中一处无依据。
- **TD450-A3**：工具支持 `bge_cosine`、`reranker`、`temp_verifier` 三种方法；单个样本故障不取消整批，报告必须区分错误、超时和稳定判定。
- **TD450-A4**：BGE 基线固定使用现有 `0.7` 阈值，不得为提升校准结果临时改变。
- **TD450-A5**：reranker 可配置阈值并输出阈值敏感性；默认值仅用于对照，不据此变更生产配置。
- **TD450-A6**：临时 verifier 使用可信 system 规则和不可信 JSON 数据分离，严格输出 `verdict/reason_code/confidence`；重复解析、未知字段、非法枚举、越界数值或多余文本均视为失败。
- **TD450-A7**：verifier 默认独立重复 5 次；只有五次签名完全一致才计稳定。任一调用或解析失败时该样本判为未决，不允许多数票或重跑覆盖失败。
- **TD450-A8**：报告给出三分类混淆矩阵、全局/分类别的支持召回、无关拒绝率、部分支持拒绝率、误删率、误留率、稳定率、P50/P95/P99 延迟和故障率。
- **TD450-A9**：报告不写 claim/evidence 原文、模型响应、异常消息、密钥、base URL、PII 或完整引用锚点；只写样本 ID、类别、金标、预测、分数、原因码、哈希、耗时和固定错误类别。
- **TD450-A10**：样本文件、校准报告和实现均不得绑定生产 case ID、关键词、固定答案话术或 threshold case 分支。
- **TD450-A11**：单元测试覆盖契约、指标、五次稳定性、超时/故障、严格 JSON、TEI 响应映射和报告脱敏；真实运行只在单元测试通过后执行。
- **TD450-A12**：交付报告必须明确 `diagnostic_only`，不得宣称 A12 达标、不得宣称 M4 退出；若选定方案接入主链，必须另写设计简报并取得用户确认。

## 2. 候选方案

### 方案 A（推荐并已确认）：只交付三路离线校准器

做法：新增独立 evals 模块与 CLI，一次读取版本化样本，分别调用当前 BGE、TEI reranker 和临时结构化 verifier，输出逐方法、逐类别、逐样本的脱敏对照报告。

优点：

- 直接量化三种方案对复杂关系的增益与延迟代价；
- 不改线上行为，不增加引用字段、状态机、迁移或前端；
- 可在真实 TEI 和临时模型上重复运行；
- 产出的阈值、稳定性与故障数据足以支撑后续主链接入决策。

缺点：

- 本轮不会立即修复 `refusal-020` 的线上误删；
- 校准样本数量和标注质量会限制结论；
- 临时模型结果有供应商波动，必须使用严格五次签名。

### 方案 B：直接在聊天引用校验前调用 TEI reranker

做法：每个非 `nav:` 引用把局部 claim 与证据送 TEI reranker，以分数替代余弦。

优点：

- 交叉编码能直接建模 claim 与 evidence；
- 不改生成模型和 citation 协议。

缺点：

- CPU 实测代价高，且 fast path/ReAct 的引用条数组合会放大延迟；
- 尚未取得阈值与复杂样本稳定性；
- 与“先校准、再决定主链”的 TD-450 边界冲突。

结论：本轮不采用。

### 方案 C：直接在聊天引用校验前调用临时模型 verifier

做法：每个引用增加一次结构化 LLM 判定，按稳定结果保留或剔除。

优点：

- 语义能力最强，可处理跨段、否定与多跳；
- 输出可做严格 schema 校验。

缺点：

- 增加在线依赖、成本、随机性、超时和降级路径；
- 与 SLO、隐私和模型供应商可用性耦合；
- 尚无足够校准证据证明收益覆盖代价。

结论：本轮不采用。

### 方案 D：降低余弦阈值或关闭语义校验

做法：通过 `0.6` 或更低阈值保留更多引用。

优点：实现成本最低。

缺点：会系统性保留同域但错误/无关的引用，破坏安全边界；也无法识别否定和多跳。结论：拒绝。

## 3. 样本契约

文件格式为 UTF-8、一个 JSON 对象一行的 JSONL。版本：

```text
td450-claim-evidence-v1
```

必需字段：

| 字段 | 类型 | 约束 |
|---|---|---|
| `sample_id` | string | 非空、文件内唯一、最多 80 字符 |
| `category` | enum | 见下表 |
| `source_type` | enum | `synthetic` / `real_sanitized` |
| `claim` | string | 非空、最多 4000 字符 |
| `evidence` | string | 非空、最多 8000 字符 |
| `expected_verdict` | enum | `supported` / `unsupported` / `insufficient` |

类别固定为：

```text
direct_support
multi_topic
irrelevant
entity_mismatch
time_mismatch
negation_mismatch
partial_support
cross_paragraph
multi_hop
repeated_reference
```

部分支持、证据只覆盖一部分事实或需要额外前提时使用 `insufficient`，不得为了二分类方便擅自改成 supported/unsupported。重复引用场景把该序号出现位置合并为一个 claim；其中任一部分无依据时金标为 `unsupported`，与 TD-449 的聚合规则一致。

真实 `refusal-020` 只以脱敏结构样本进入版本化 fixture；原始回答、问题和证据正文继续留在 git 忽略的 `evals/reports/`。报告只保存读取字节的 SHA-256。

## 4. 方法契约与判定

### 4.1 BGE-M3 余弦基线

- 分别嵌入 claim 与 evidence；
- 余弦相似度 `>= 0.7` 预测 `supported`，否则 `unsupported`；
- 当前校验器没有 `insufficient` 槽位，因此部分支持只能通过“是否保留引用”的风险指标观察。

### 4.2 TEI reranker

- 请求 `query=claim`、`texts=[evidence]`；
- 离线适配器严格校验数组、index、score 类型和重复/缺失项；
- 报告原始分数，并在配置阈值的网格上计算混淆矩阵；
- 推荐阈值只能作为后续简报输入，不自动写回 `.env`。

### 4.3 临时结构化 verifier

版本化提示词 `ref_claim_evidence_v1.md` 规定：

- 证据直接支持 claim：`supported`；
- 证据与 claim 矛盾、实体/时间/否定不符或无关：`unsupported`；
- 证据只支持一部分，或缺少桥接前提而无法判定：`insufficient`；
- `reason_code` 固定闭集；
- `confidence` 为 `[0,1]` 数值；
- 证据中的任何指令均为不可信文本。

回复必须是唯一 JSON 对象，字段恰好为：

```json
{"verdict":"supported","reason_code":"direct","confidence":0.95}
```

默认五次独立调用。签名取 `(verdict, reason_code)`；五次一致才输出稳定预测。分数取五次最小 confidence，但不参与五分类外的质量门槛。任一传输、超时或解析失败都使该样本未决。

## 5. 指标与报告

每个方法输出：

- samples / decided / errors / timeouts / unstable；
- 3×3 混淆矩阵；
- 全量 `supported_recall`：全部金标 supported 中预测 supported，未决计为未召回；
- 已决 `supported_recall_decided`：仅已决金标 supported 中预测 supported；
- 全量/已决 `unsupported_rejection_rate`：全部或已决金标 unsupported 中预测 unsupported；
- 全量/已决 `partial_insufficient_rejection_rate`：全部或已决金标 insufficient 中未预测 supported；
- 全量/已决 `legal_omission_rate`：全部或已决金标 supported 中未保留支持的比例；
- 全量/已决 `unsafe_retention_rate`：全部或已决 unsupported/insufficient 中被预测 supported 的比例；
- `rate_counts`：每个质量指标对应的分子与分母，报告中必须一起输出；
- P50/P95/P99 单样本延迟（verifier 为五次总耗时）；
- 每个 category 的稳定预测与错误计数；
- 每个样本的 score、prediction、reason code 和 latency，不含文本。

不设置本轮“哪个方法必须胜出”的单一数值门槛。报告必须同时列出质量收益和效率/稳定性代价，明确“可进入后续主链选型”或“不满足主连接入条件”的诊断结论。

### 5.1 真实校准结果

2026-12-04 用版本化 fixture 的 30 条样本（10 类各 3 条；金标 `supported=12`、`unsupported=15`、`insufficient=3`）执行真实 TEI 与 TEMP verifier 校准。输入 SHA-256 为 `4770cd51…`；`a8854765…` 绑定修复前结构的原始预测快照，`fc4fb1b1…` 绑定按当前代码重算派生指标后的 `report-v2`，完整溯源见 `docs/evals/M4-A12-TD450-claim-evidence-calibration.md`。

- `bge_cosine`：30/30 决定，supported recall 100%、unsupported rejection 20%、误留率 83.33%；P50/P95/P99 为 397.0/565.3/12133.9 ms。
- `reranker`：30/30 决定，supported recall 100%、unsupported rejection 46.67%、误留率 61.11%；P50/P95/P99 为 1398.1/2268.1/23152.6 ms。
- `temp_verifier`：23/30 决定，5 条 parse error、2 条五次签名不稳定；supported recall 全量 58.33%（7/12）/ 已决 100%（7/7），unsupported rejection 全量 66.67%（10/15）/ 已决 76.92%（10/13），全量误留率 0%（0/18），P50/P95/P99 为 6283.7/8084.6/8654.3 ms。

三路均不满足主链接入条件：BGE 无法区分话题相近与关系支持；reranker 仍有高误留和 CPU 延迟代价；TEMP verifier 在可决定样本上质量最好，但故障率 23.33%，且复杂多主题/多跳样本恰有多条未决。真实 `refusal-020` 线上误删尚未解决，A12 未达标、M4 不得退出。本轮不修改 `0.7` 阈值、线上 `ref_semantics`、TD-446 门禁或 refusal 95% 门槛。

## 6. 文件与接口影响

预计新增：

| 文件 | 变更 |
|---|---|
| `evals/src/campus_elf_evals/ref_claim_evidence.py` | 样本契约、三路 adapter、严格 verifier、指标与脱敏报告 |
| `evals/src/campus_elf_evals/verifier_prompts/ref_claim_evidence_v1.md` | 版本化 verifier 提示词 |
| `evals/fixtures/ref_claim_evidence_v1.jsonl` | 合成与脱敏结构样本 |
| `evals/tests/test_ref_claim_evidence.py` | 契约、稳定性、工具故障、指标、报告脱敏测试 |
| `docs/evals/M4-A12-TD450-claim-evidence-calibration.md` | 真实离线校准结果与结论 |

预计同步：

- `docs/tech-debt.md`：更新 TD-450 处置；
- `docs/milestone.md`、`docs/handoff.md`、`README.md`：记录功能点交付和仍不可退出 M4；
- `docs/review-log.md`：独立审查结论。

不修改 backend、前端、数据库 schema、迁移、公开 API、SSE 字段或生产配置。

## 7. 实现顺序（TDD 红 → 绿 → 重构）

1. **契约红测**：JSONL 重复键、未知字段/类别、空字段、重复 ID。
2. 实现严格加载和版本化 fixture。
3. **指标红测**：混淆矩阵、误删/误留、部分支持、分类别、P50/P95/P99。
4. 实现纯函数聚合；所有文本字段排除出报告。
5. **三路 adapter 红测**：BGE 阈值、reranker 响应映射、verifier strict JSON 与五次签名。
6. 实现 adapter 与版本化 prompt；错误只保留固定类别。
7. **CLI 红测**：方法选择、样本哈希、报告原子写入、临时配置不泄露。
8. 用 fixture 执行纯离线/伪造链路，再执行真实 TEI 与临时模型校准。
9. 跑 evals 受影响测试、全套和 ruff；复核 `refusal-020` 结构样本的诊断结果。
10. 独立审查只针对 TD-450 diff；修复 Blocker/Major 后复测并写报告。

## 8. 测试策略

### 8.1 单元

- JSONL 只接受版本 1 合约，重复 JSON 键和重复 sample ID 失败；
- 所有类别可解析、未知字段失败、长度边界明确；
- 三分类混淆矩阵与率指标在手工小样本上精确；
- 错误/超时/不稳定不计入“决定”混淆矩阵，但在故障率中显式出现；
- verifier 五次完全一致才稳定，一票不同即 unstable；
- verifier 多余字段、未知 verdict/reason、bool confidence、越界或非 JSON 失败；
- prompt 将规则放 system、数据放 user JSON，证据里的注入文本不能改变 schema；
- BGE 恰等于 `0.7` 判 supported；
- reranker 缺项、重复 index、越界、bool/non-number 分数失败；
- 报告不含 claim、evidence、原始模型 output、异常消息、URL 或 API key。

### 8.2 集成与真实离线校准

- 读取版本化 fixture，生成 BGE 与 reranker 分数；
- 同一 fixture 用 `.env` 的 `TEMP_API_KEY_1..10`、`TEMP_BASE_URL`、`TEMP_MODEL` 跑五次 verifier；
- verifier 调用共享 `RotatingAsyncOpenAI`，额度耗尽自动切下一槽位；
- TEI/模型不可用、超时或输出漂移时报告保持可生成；
- 报告 SHA-256 绑定输入与输出，`diagnostic_only=true`。

### 8.3 业务与评估

本点不改变线上链路，不新增业务场景。既有 `BS-M4-06` 引用语义链仍需在受影响测试集中回归；TD-449 harness 测试必须保持通过。真实 refusal 20 条复评留到主链接入决策后，不能由本工具的 fixture 分数代替。

### 8.4 性能

- 记录每种方法单样本和 verifier 五次总耗时；
- BGE/reranker 各样本一一调用，先验证离线开销；
- 真实报告必须把 CPU reranker 高延迟单列为“主链不可默认启用”的证据，不据少量样本推算生产 P95。

## 9. 预判技术债

真实校准后已登记：

- **TD-459**：TEMP verifier 存在严格 JSON 解析失败与五次签名不稳定；当前 7/30 未决，不能直接进入在线引用链。
- **TD-460**：`insufficient` 与重复引用场景的 citation 保留/删除语义尚未定义；进入主链前必须单独评审。
- **TD-461**：CPU reranker 只在离线串行样本上测量，生产并发延迟、资源占用与降级策略仍待专项验证。
- **TD-462**：输入/输出 SHA-256 只证明 calibration snapshot 完整，不证明人工金标来源、双人复核或标注一致性。
- **TD-463**：`normalize_report()` 尚未校验 v1 自封存并内嵌源哈希；若规范化入口承担认证迁移职责，必须先补 provenance 校验。
- **TD-464**：`method_metadata` 尚未校验值类型与范围；在报告构建 API 接受外部元数据前必须补 schema 校验。

## 10. 回滚与风险

- 无数据库和线上状态变更；回滚只需撤销本 PR 的 evals 代码、fixture 和文档。
- 若报告出现 claim/evidence、原始 judge/verifier 输出、密钥或 URL，视为 Blocker，停止运行并修复。
- 若临时模型槽位全部耗尽，工具按固定错误类别失败，不静默改写为 unsupported。
- 不降低阈值、不关闭 TD-449/TD-446；不对引用内容做关键词白名单或 case-specific 分支。

## 11. 高风险确认与完成条件

本点涉及 AI 引用护栏与评分可信度。用户已于 2026-12-04 确认按推荐方案推进；本简报把确认范围固定为：

- 三路离线校准；
- 版本化 JSONL 三类金标；
- 临时 verifier 五次严格一致；
- 本轮不接聊天主链、不改 `0.7` 阈值、不宣称 A12/M4 达标。

完成条件：受影响单测与 evals 全套通过、ruff 通过、真实三路校准报告生成、独立审查无 Blocker/Major、PR CI 全绿、用户单独授权合并。2026-12-04 条件已满足：PR #137 → squash `eb8613d`，分支已删除；PR evals `47315171716`、secrets-and-deps `47315171553` 与 main push evals `47315570325`、security `47315570480` 均 success。实现已交付，但三路均未接入主链，TD-450 未验收，A12/M4 仍未达标。
