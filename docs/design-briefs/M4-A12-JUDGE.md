# M4-A12-JUDGE — TD-365 faithfulness 评分完整性 设计简报

| 项 | 内容 |
|---|---|
| 日期 / ID | 2026-11-29 / M4-A12-JUDGE / TD-365 |
| 当前阶段 | 实现完成并真实复评（待 PR）；只收口 faithfulness 评分缺失的有界诊断/恢复，不改分母、阈值、语料与历史报告 |
| 授权依据 | 用户 2026-11-29「开始下一步任务」；TD-361–368 逐点路线已在 `docs/milestone.md` 与用户确认记录中登记，TD-365 为其中独立 evals 点 |
| 上游 | requirements A12（85/100/90/95/80）；spec OBS-03；milestone §7.2/§7.4；test-plan §6.2/BS-40；`docs/tech-debt.md` TD-360/365；`docs/design-briefs/M4-EVAL-ragas.md` D3-A、TD-360 注记 |
| Git 基线 | `main` @ `2740d2d`，工作树干净；功能分支 `feature/td-365-a12-judge` |
| 本实现阶段非目标 | 不改 A12 五线阈值/分母/语料；不改 judge `strict-repeat-v1`；不声称 A12 达标或 M4 可退出；不修复回答生成端（TD-353 等）；不重评历史分数；不恢复 TD-362/EVAL-A8 |

## 1. 问题与验收

2026-11-25 full195 报告中 faithfulness 应评 46 条（`kb_qa` 23 + `citation` 23），只有 37 条有效评分，均值 0.9184 仅作诊断；9 条未评。逐条核查报告 JSON 后，9 条分两类：

- 8 条**零引用**（`turn.citations` 为空）：`citation-008/014/022/023`、`kb_qa-001/014/021/022/023` 中实为 8 条，其中多数已被确定性断言记为 `citation_missing`；没有可评的被引证据文本，faithfulness 无法计算。当前 `qa_runner.score_all` 用 `and turn.citations` 静默跳过，`faithfulness=None` 且 `faithfulness_error=None`，属于“无诊断的空洞”。
- 1 条 **provider/judge 空 JSON**（`kb_qa-001` 实际抛 `InstructorRetryException`，NLI 输出 `Invalid JSON: EOF while parsing a value at line 1 column 0`）：属于评分链外部错误，当前只记录一次、不重试。

根因判断：`score_all` 对零引用/未完成回合静默跳过；`_faith` 单次调用、无有界重试；报告没有区分“无证据可评”“provider 故障”“评分值非法”。

| 编号 | 完成时必须有的证据 |
|---|---|
| E1 | 46 条 faith 用例逐条有显式处置：`scored` 或带原因码的未评；不再出现无诊断的空 `None` |
| E2 | 可重试错误（provider/metric/非法值）有**有界**重试（默认 3 次、可配），记录 `attempts`/`recovered`；不可重试原因（零引用、未完成回合、被引块不可取）不重试 |
| E3 | 分母恒为 46；任一未评仍判「未定论/不达标」；缺失不当 0、不当通过；成功子集均值仅诊断 |
| E4 | 报告 JSON 每例含 `faithfulness_status/attempts/recovered`，并有 `faithfulness_diagnostics` 汇总（expected/scored/missing/by_reason/missing_ids）；不落原始 provider 错误文本、密钥、base_url |
| E5 | 用 `.env` 临时模型对 46 条真实复评，记录 scored/recovered/仍缺失及原因；A12 五线与 M4 退出结论不变 |
| E6 | 受影响单测与 fake 编排链、ruff 通过；独立审查 0 Blocker/0 Major |

## 2. 候选方案（含当前默认）

| 方案 | 做法 | 优点 | 缺点 / 风险 | 对 spec/design 影响 |
|---|---|---|---|---|
| 0：当前默认 | 零引用/未完成静默跳过；`_faith` 单次调用；错误只记一次 | 零改动 | 缺失不可诊断；provider 瞬时错误永久丢失；报告无法区分原因 | 维持 TD-365 缺陷，不选 |
| **A：逐例有界重试 + 显式处置（推荐）** | `score_all` 逐条判定：非 faith/禁用→`not_applicable/disabled`；未完成→`incomplete_turn`；零引用→`no_citations`（均不重试）；其余最多 N 次调用，仅对 provider/metric/非法值重试，首个合法值即接受并记 `attempts/recovered` | 代码集中一处；失败才重试，成本天然有界；`attempts/recovered` 已能表达恢复；不改 judge 协议 | 每例最多 N 次，极端故障耗时线性上升（N 默认 3、可配，代码与 CLI 均硬上限 1..10） | 仅扩展评估诊断；分母/阈值/语料不变 |
| B：两阶段恢复 | 第一遍全部 1 次；第二遍只对失败用例再跑 N-1 次并合并 | 初评/恢复分离清晰；可加全局恢复预算 | 代码与状态两套；与 A 成本等价但复杂度更高，无额外保证 | 同上 |
| C：缺失按 0 或缩小分母 | 零引用按 0 分，或把零引用移出 46 分母 | 读数“变完整” | 把评估不可用混成质量 0 分，违反 TD-360/365 明确口径；缩小分母等于挑选样本 | 破坏 A12 口径，拒绝 |

选择 **A**。理由：E1–E4 都能在单次逐例流程内表达；重试只在失败后发生，成本有界；不改变 judge `strict-repeat-v1`，也不改变已确认的 46 分母与 90% 阈值。B 的“两阶段”只是把 A 的内部循环拆成两个循环，在当前规模没有额外正确性收益，记为备选并延后。

## 3. 技术细化

### 3.1 状态与错误分类

- `scored`：数值为 `int/float`（排除 `bool`）、有限、`0.0..1.0`。
- `no_citations`：faith 类别但 `turn.citations` 为空。
- `incomplete_turn`：`turn.done is None`。
- `context_unavailable`：被引块取文失败（不可重试）。
- `provider_error`：ragas/metric 的外部调用异常（可重试）。
- `invalid_value`：返回 NaN/Inf/越界/类型错误（可重试）。
- `metric_error`：其它评分实现异常（可重试）。
- `disabled` / `not_applicable`：未启用 faithfulness 或非 faith 类别。

分类在 `_faith` 抛出处打标（取文失败 vs 评分调用失败），避免依赖异常原文；报告只落异常类型名，不落 provider 消息。

### 3.2 重试边界

- 默认 `max_attempts=3`，CLI `--faithfulness-attempts` 可配，必须 ≥1。
- 只对 `provider_error/invalid_value/metric_error` 重试；每例遇到首个合法值立即停止。
- 记录 `attempts`（实际调用次数）与 `recovered`（首次失败后成功）。
- 运行前打印有界计划（faith 用例数、最大尝试次数），满足“真实复评前报成本”。

### 3.3 聚合与报告

- `faithfulness` 线 `total` 恒为 faith 类别条数（full 下 46）。
- `scored` 仍要求数值合法且无错误；`missing = total - scored`；`met` 仅在 `missing==0 且均值≥0.90`。
- 备注追加未评原因计数（如 `no_citations=8、provider_error=1`），不含原文。
- 新增 `GateLine.scored_count/missing_count/missing_reasons` 与报告顶层 `faithfulness_diagnostics`；每例新增 `faithfulness_status/attempts/recovered`。

### 3.4 定向真实复评

为在不重花 195 条的前提下复评 46 条，给 CLI 增加可选 `--categories kb_qa,citation`：必须先通过完整源 manifest 校验，再按类别过滤 `cases`；报告元数据记录类别过滤，文件名用可辨识的 mode 后缀。该过滤器同样服务于 milestone §7.2「受影响类别重收」。

## 4. 实现顺序（数据 → 评估接口 → 报告）

1. **数据模型**：新增 `qa_faithfulness.py`（`FaithfulnessResult`、状态常量、`FaithfulnessError`、`score_faithfulness`）；扩展 `CaseOutcome` 字段。
2. **评估接口**：`qa_runner.score_all` 调用 `score_faithfulness`，接收 `faithfulness_attempts`；`_faith` 对取文/评分错误打标；CLI 增加 `--faithfulness-attempts`、`--categories`。
3. **报告**：`qa_report.aggregate` 计算 `missing_reasons`；`write_reports` 输出 summary 与每例状态。

TDD 红→绿清单：

- `scored` happy path；`no_citations`/`incomplete_turn` 不调用 scorer；`provider_error` 失败后成功→`recovered`；全失败→`provider_error` 且有界次数；非法值→`invalid_value`；不可重试错误不重试；非 faith/禁用状态。
- `score_all` 透传状态并保留既有确定性/judge 行为；`faithfulness_attempts` 默认 1 兼容旧测试；定向 retry 用例。
- `aggregate` 46 分母、缺失原因计数、缺一不达标；`write_reports` 诊断块与每例字段、脱敏字段保持。
- CLI 类别过滤：选 kb_qa,citation → 46；未知类别报错；完整源校验优先。

## 5. 测试策略

- 单元：`tests/test_qa_faithfulness.py` 覆盖状态/重试/边界；`tests/test_qa_score.py`、`tests/test_qa_report.py` 回归。
- 集成（fake SSE/judge/faith）：`tests/test_qa_runner.py` 编排链与类别过滤；不得冒称真实模型验证。
- 真实评估：`.env` 临时模型 + 当前 e2e 栈，`--full --categories kb_qa,citation` 重收重评 46 条，出具脱敏报告；A12 五线仍按全量 195 判，不能用 46 条子集宣称达标。
- 静态门禁：`uv run ruff check src tests`；受影响 pytest。backend 不改。
- 审查：独立 review agent 审 `git diff --staged`，结论入 PR 与 `docs/review-log.md`。

## 6. 预判技术债 / 处置

- TD-365 本身：本轮完成后按证据更新处置（完成/仍开放），不得因“诊断变清晰”就宣称 A12 达标。
- 零引用导致无法计算是回答生成/引用缺失问题，归 TD-353 及后续质量点；本轮只把“不可评”显式化，不修生成端。去向：M4-A12-FALLBACK/REFUSAL/MULTI 与最终 full195。
- 重试引入额外模型调用成本：已用默认 3 次上限 + 运行前打印计划控制；真实复评前报告范围与上界。
- `--categories` 子集报告不可当作 A12 全量达标证据：在报告 meta 记录过滤并以 mode 后缀区分，文档注明。去向：§7.2 受影响类别重收。

## 7. 高风险确认

本点为评估评分链诊断/恢复，不涉及认证、租户隔离、权限、状态机、删除、发布、加密或产品 AI 护栏；按已确认的 TD-365 口径执行，无需另行确认评分语义。分母、阈值、语料、历史报告保持不变。

## 8. 实现期补充（2026-11-30）

### 8.1 ragas 结构化输出 token 预算

真实探测发现：临时模型是推理型模型（`DeepSeek-V4.1-Flash-1017`），结构化 NLI 输出会先消耗推理 token；当 `max_tokens` 偏小时（历史默认 1024，或 provider 截断），`message.content` 可能为空，ragas 抛 `Invalid JSON: EOF while parsing a value`。这与 2026-11-25 `kb_qa-001` 的 `InstructorRetryException` 一致。

- 宿主探测：`max_tokens` 16 时 content_len=0；`max_tokens` 512/2048 时 content_len>0；单条 ragas faithfulness 在 `max_tokens=8192` 下 11s 返回 1.0。
- 因此 `llm_factory(..., max_tokens=faithfulness_max_tokens)`，CLI 新增 `--faithfulness-max-tokens`（默认 8192，≥256）。这是给结构化输出留足预算，不放松指标、不改 judge 协议。
- 有界重试仍是第二道保护：若 provider 仍偶发空 JSON，按 `provider_error` 重试，默认最多 3 次。

### 8.2 真实复评环境注记（非产品缺陷）

本次真实复评时，e2e backend 容器对公网 443 的 TLS 被本机环境层重置（连 `example.com` 同样 `SSLEOFError`），而宿主机到临时 provider 正常、容器到宿主机网关可达。为完成真实链路复评，使用仅监听本机回环/网关的临时 HTTP 中继把容器 LLM 调用转发到宿主机出口（脚本位于 git 忽略的 `evals/reports/`，不入库）。该现象属本机 Docker 出口环境问题，不作为 TD-365 代码结论；A12 五线与 M4 退出仍按原门槛判定。

### 8.3 真实复评结果（2026-11-30，`.env` 临时模型 `DeepSeek-V4.1-Flash-1017`）

- 采集：`--full --collect-only --concurrency 1` 对 `kb_qa`+`citation` 46 条重新收集答案；评分：`--full --score-only --collected <collected> --categories citation,kb_qa --judge-repeats 5`（同一 collected，不重花 answer）。
- faithfulness 汇总（`faithfulness_diagnostics`）：`expected=46`、`scored=34`、`missing=12`、`missing_reasons={no_citations: 12}`；成功子集均值 **0.9688 仅作诊断**；`recovered=0`、`invalid_value=0`、`provider_error=0`（`max_tokens=8192` 后未再出现空 JSON）。
- 缺失 ID（12 条均零引用，属回答/引用生成侧，归 TD-353）：`citation-001/002/007/011/014/020/021/022/023`、`kb_qa-021/022/023`。
- 门禁（46 条子集诊断）：overall `0.7174`、faithfulness `0.9688`（未定论）、safety/refusal/classification 因该子集无此类用例判 FAIL——**整体 FAIL**。A12 五线仍未达标、M4 不得退出。
- 报告：`evals/reports/m4-ragas-full-citation-kb_qa-20261129-170433.json` / `.md`（当前代码 `--score-only`，`meta.diagnostic_only=true`，`judge_protocol=strict-repeat-v1`）。
- 与 2026-11-25 基线对比：基线 9 条未评（8 条零引用 + 1 条 judge 空 JSON，`faithfulness=None` 无诊断）；本次全部逐条显式归因，零引用记 `no_citations` 不计 0、不通过。零引用条数随本次新收集答案变为 12，属生成侧波动，非评分缺陷。
- 子集报告 `meta.diagnostic_only=true` 且门禁强制 `met=false`，仅作 46 条诊断证据，不能宣称 A12 全量达标。
