# M4-A12 TD-450 claim–evidence 离线校准（诊断）

> 日期：2026-12-04。状态：**离线校准与选型证据完成；三路均未接入聊天主链，TD-450 未验收，A12/M4 未达标。**
>
> 本报告固定 `diagnostic_only=true`。它用于比较复杂 claim–evidence 判定方法的收益、故障与延迟，不能证明 A12 达标，也不能作为 M4 退出证据。
>
> 交付记录：PR #137 → squash `eb8613d`，分支已删；PR evals `47315171716`、secrets-and-deps `47315171553` 与 main push evals `47315570325`、security `47315570480` 均 success。

## 1. 输入与可复现性

- 契约：`td450-claim-evidence-v1`
- 报告 schema：`td450-calibration-report-v2`
- Fixture：`evals/fixtures/ref_claim_evidence_v1.jsonl`
- 样本：30 条，10 个类别各 3 条
- 金标分布：`supported=12`、`unsupported=15`、`insufficient=3`
- 输入 SHA-256：`4770cd5198c217214673b1fe4fafe2b185a026bf1f63da32ef45773f8d823128`
- 原始预测快照 SHA-256：`a885476521eca49c19736942d42ca7ed02b2c71ee038a7a2b666834c77135565`
- 规范化 v2 报告 SHA-256：`fc4fb1b1072c38746a1428b631aa7b0da1b80aa075fe87731f21f18463be1887`
- 临时模型：`DeepSeek-V4.1-Flash-1017`
- 临时密钥：只从 `.env` 的 `TEMP_API_KEY_*` 读取；当时非空槽位 9 个，报告未写入任何密钥值、base URL、claim/evidence 原文、模型原始响应或异常原文。

原始 JSON/Markdown 运行产物位于 Git 忽略目录
`evals/reports/td450-calibration-20261204.*`。该 JSON 的 `a8854765…` 绑定真实模型调用后的原始 `report-v1`
快照；它的结构早于本轮审查修复，`rates` 是已决口径且没有 `rate_counts`，不能直接与下文全量口径逐字段比较。

本文展示的全量/已决指标由该原始快照里的逐样本预测按当前代码重算，并封存为
`evals/reports/td450-calibration-20261204-v2.json`（`report-v2`，
`fc4fb1b1…`）；Markdown 对照件为同目录 `td450-calibration-20261204-v2.md`。规范化只重算派生统计，
没有重新调用 TEI 或临时模型，所以 `generated_at`、预测、分数、状态、逐样本耗时与输入哈希均沿用原始快照。
`output_sha256` 对整份规范化负载取哈希；修改 `rates`、`rate_counts`、元数据或时间戳都会改变该值。

复算入口为 `normalize_report(report_v1, load_samples(fixture))`：它校验旧 schema、契约、输入哈希和
`diagnostic_only`，逐样本重建 `MethodPrediction`，重算全量/已决指标及 reranker 阈值网格，再交给
`seal_report()` 封存。仓库保留的原生快照复算测试在本机可得到完全相同的
`fc4fb1b1…`；干净 clone 中没有被 Git 忽略的原始运行产物时，该精确快照用例会跳过，但合成
v1→v2 规范化路径仍有常规单元测试覆盖。

## 2. 三路对照

| 方法 | 决定/总数 | Error | Unstable | supported recall | unsupported rejection | partial rejection | 误删率 | 误留率 | P50/P95/P99 ms |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `bge_cosine`（阈值 0.7） | 30/30 | 0 | 0 | 100%（12/12） | 20%（3/15） | 0%（0/3） | 0%（0/12） | 83.33%（15/18） | 397.0/565.3/12133.9 |
| `reranker`（阈值 0.5） | 30/30 | 0 | 0 | 100%（12/12） | 46.67%（7/15） | 0%（0/3） | 0%（0/12） | 61.11%（11/18） | 1398.1/2268.1/23152.6 |
| `temp_verifier`（严格五次，全量 / 已决） | 23/30 | 5 | 2 | 58.33%（7/12）/ 100%（7/7） | 66.67%（10/15）/ 76.92%（10/13） | 100%（3/3）/ 100%（3/3） | 41.67%（5/12）/ 0%（0/7） | 0%（0/18）/ 0%（0/16） | 6283.7/8084.6/8654.3 |

指标解释：

- 全量口径把 Error/Unstable 视为“未安全保留”：例如 verifier 的 `legal_omission_rate` 为 5 条金标 supported 未决，故为 41.67%（5/12）；已决口径只比较实际返回预测的样本。
- 未决在非支持类全量指标中按“没有保留为 supported”计入安全侧，因此不计为误留；因此同一未决样本会在 supported 召回/误删指标中计为失败，而在非支持类拒绝/误留指标中计为未保留为支持。
- `unsupported rejection` 的全量口径为 15 条 `unsupported` 中预测为 `unsupported` 的比例；verifier 的已决口径只统计其中 13 条已决样本。
- `partial rejection` 的全量口径为 3 条 `insufficient` 中未预测为 `supported` 的比例。
- `误留率` 是 `unsupported + insufficient` 中被预测为 `supported` 的比例。
- 报告 JSON 同时输出 `*_rate` 与 `*_rate_decided`，并用 `rate_counts` 给出每个指标的分子/分母，避免把已决分母误读成整类分母。

## 3. BGE 与 reranker

BGE 在直接支持、无关、跨段、多主题和多跳等合成关系上保留了全部 `supported`，但对实体、时间、否定、部分支持和重复引用中的错误关系几乎没有识别力。高 `supported recall` 与 83.33% 误留率同时出现，说明余弦相似度仍偏向“话题相近”，不足以作为复杂关系的主链判据。

Reranker 把 `unsupported rejection` 提升到 46.67%，并把误留率降到 61.11%，但仍有大量错误关系被判为支持；CPU 单样本 P50/P95 已到 1398.1/2268.1 ms，P99 为 23152.6 ms。离线结果也不能代表生产并发，因此不满足聊天主链接入条件。

阈值敏感性只用于后续选型，不写回线上配置：

| 阈值 | unsupported rejection | supported recall | 误删率 | 误留率 |
|---:|---:|---:|---:|---:|
| 0.50 | 46.67% | 100% | 0% | 61.11% |
| 0.70 | 53.33% | 100% | 0% | 55.56% |
| 0.85 | 66.67% | 100% | 0% | 44.44% |
| 0.95 | 66.67% | 91.67% | 8.33% | 44.44% |
| 1.00 | 100% | 0% | 100% | 0% |

## 4. 临时结构化 verifier

verifier 只在五次调用均成功且 `(verdict, reason_code)` 完全一致时计入已决定样本。7 条未决样本如下：

| sample_id | 状态 | 固定原因码 |
|---|---|---|
| `multi-topic-001` | error | `verifier_parse_error` |
| `multi-topic-002` | error | `verifier_parse_error` |
| `time-mismatch-001` | unstable | `verifier_unstable` |
| `negation-mismatch-001` | unstable | `verifier_unstable` |
| `cross-paragraph-001` | error | `verifier_parse_error` |
| `multi-hop-001` | error | `verifier_parse_error` |
| `multi-hop-003` | error | `verifier_parse_error` |

分类别结果：

| 类别 | 正确/已决定 | 未决 |
|---|---:|---:|
| `direct_support` | 3/3 | 0 |
| `irrelevant` | 3/3 | 0 |
| `entity_mismatch` | 3/3 | 0 |
| `partial_support` | 3/3 | 0 |
| `cross_paragraph` | 2/2 | 1 error |
| `multi_topic` | 1/1 | 2 error |
| `multi_hop` | 1/1 | 2 error |
| `negation_mismatch` | 2/2 | 1 unstable |
| `time_mismatch` | 2/2 | 1 unstable |
| `repeated_reference` | 0/3 | 0 |

在可决定样本上，verifier 对实体、部分支持等关系有明显质量收益；但解析与稳定性故障率合计 23.33%，且 `multi_topic`、`multi_hop` 恰好是 TD-450 需要覆盖的复杂类别。严格五次协议不得改成多数票或静默重跑，现有结果不能证明它可安全加入在线引用链。`repeated_reference` 三条均被稳定判为 `insufficient`，也说明“部分支持时引用去留”的线上语义必须先定义。

## 5. 结论与边界

- 三路都没有同时满足复杂关系质量、稳定性和主链延迟条件，本轮不选择任何一路接入聊天主链。
- BGE 的 0.7 阈值、TD-446 确定性序号门禁、TD-449 局部上下文校验均保持不变。
- 真实 `refusal-020` 的线上误删仍未由本校准解除；TD-450 只完成“离线校准与选型证据”，未完成线上修复或验收。
- A12 五线仍未达标，M4 不得退出。下一次真实 refusal 复评仍按 20 条完整分母、严格五轮和 95% 门槛执行。
- 后续若选择模型型 verifier 或 reranker，必须另写主链接入设计简报，重新定义失败降级、部分支持 citation 语义、隐私、并发性能与可观测性，并单独取得用户确认。

已登记后续技术债：

- TD-459：TEMP verifier 严格 JSON 解析与五次稳定性故障。
- TD-460：部分支持时 citation 保留/删除语义未定义。
- TD-461：CPU reranker 的生产并发性能未验证。
- TD-462：试样哈希只证明快照完整，不证明人工金标来源真实性。
- TD-463：规范化入口尚未校验 v1 自封存并内嵌源哈希；当前由文档双哈希与精确复算外部核验。
- TD-464：`method_metadata` 仅校验键白名单，值类型与范围校验留到构建 API 接受外部元数据前。
