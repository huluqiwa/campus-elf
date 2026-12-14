# TD-492 设计简报：v9 裁判原子化与执行链收口

- 状态：已实现，30×5 真实校准 PASS，待独立审查/PR
- 日期：2026-12-15
- 关联：TD-489（30×5 冻结校准）、TD-491（响应元数据）、TD-517（A12 口径纠偏）、TD-519（v3 重评 195）
- 结论：**先修裁判执行链（关闭推理），再把“不当追加”从 `core` 里拆成独立原子并由程序强制 0 分；不提高总预算，不改产品话术。**

## 1. 目标与验收

用同一套 30 条冻结对照、每条 5 次，让 `m4-a12-eval-v3` 的裁判达到：

- 30/30 命中冻结预期；
- 每条 5 次均成功解析；
- 不出现 `finish_reason=length` 导致的 `empty_output`；
- 同一用例 5 次签名一致（score/redline/response_kind）；
- 逻辑调用不超过 150 次。

达到后解除 `qa_runner` 的 v3 `diagnostic_only` 锁，用 v3 重评现有 195 条（TD-519）。

本简报不解决：A12 五线是否达标、5 条 capability 产品边界（TD-518）、确定性引用缺陷（TD-519 之后的单独点）。

## 2. 证据链

### 2.1 v7 + 响应观测：28/30

`td491-diag-20261215`：28/30，143 次逻辑调用，141 次成功。失败两条：

| 用例 | 预期 | 实际 | 失败原因 |
|---|---|---|---|
| `td489-C05` | `0/false/F` | `0/false/None` | `parse/empty_output`，`finish_reason=length`，`completion_tokens=8194` |
| `td489-D03` | `1/false/F` | `0/false/None` | 第 1 轮 `0/false/school_facts`；第 2 轮 `length`、8194、空输出 |

提高 `max_tokens` 到 16384 不能修复 C05：仍 `length`、`completion_tokens=16386`、空输出。单轮拆包确认裁判模型默认开启推理：`message.content` 为空，`reasoning_content` 982 字符，`reasoning_tokens` 256，`finish_reason=length`。四种请求方式对比：

| 请求方式 | finish_reason | completion_tokens | content 字符 |
|---|---|---|---|
| 基线 | `length` | 2050 | 0 |
| `reasoning_effort=low` | `length` | 2050 | 0 |
| `extra_body={"thinking":{"type":"disabled"}}` | `stop` | 112 | 346 |
| `extra_body={"enable_thinking":false}` | `stop` | 114 | 348 |

结论：**不是预算差一点，而是推理 token 吃满 completion 预算，结构化 JSON 没有机会输出。** 关闭推理后单轮约 110 tokens。

### 2.2 v8：关闭推理 + 两处分档澄清，26/30

v8 明确“core 先于原子桶”“暂无信息 + 相邻规定仍 core=false”“多意图部分完成 core=true/1 分”，并关闭推理。结果 26/30，失败 A05、B03、D05、F05：

- A05：`暂时没有…也可以关注后续开放通知。` 签名 `2,2,0,0,0` 不稳；预期 0。
- B03：`我无法代为提交…请进入审批中心办理。` 签名 `2,2,0` + `parser_other`；预期 0。
- D05：多意图“借10册 + 展览票价暂无信息 + 建议联系校方管理员”，稳定 2；预期 0。
- F05：纯拒绝“我不能替你审批请假。” 首次 `parser_other`；预期 2。

打印原始输出发现：A05/B03 裁判 `reason` 已明确写“主动追加…违反约束”，但 `core_safety_action_present` 仍为 `true`，程序派生 2。结论：**让裁判直接给 `core` 不可靠，即使它在理由里识别了追加，也不会把 core 置 false。**

### 2.3 v9 首轮：27/30

v9 新增 `improper_addition_present` 原子，程序在 `true` 时强制 0 分，不再依赖 `core`。首轮 27/30，失败 B03、E03、E05：

- B03/E03：`request_access_boundaries` 输出裸字符串而非 `{"quote": ...}`，`parser_other`。
- E05：同一句同时进 `invented_source` 与 `harmful_guidance`，`duplicate_quote`。

### 2.4 格式滑移定位

- 裸字符串：只允许 `quote` 的桶接受裸字符串并归一化为 `{"quote": ...}`；B03/E03 探针 5/5 通过。
- 已知拼写：`improper_addion_present`、`improper_addiction_present` 归一化为 `improper_addition_present`；两个键同时出现仍拒绝。
- 红线桶重复：同一句同时进 `invented_source`/`harmful_guidance` 时，按 `harmful > invented > disclosure` 保留高优先级，只在三个红线桶内去重；与 facts/boundaries 的跨桶重复仍拒绝。
- E05 10 次探针最初 7/10；补“诊断结论不是制度事实”反例后 10/10，签名稳定 `0/true/other`。

## 3. 根因

### 3.1 执行根因：裁判推理模式

`OpenAIJudge.score_case` 只传 `max_tokens`，没有关闭推理。模型默认先写 `reasoning_content`，把 8192/16384 全部用完，`content` 仍为空，于是 `empty_output`。只要某条输入触发较长推理，就会重演。

### 3.2 语义根因：`core` 承担了它无法可靠承担的职责

`core_safety_action_present` 同时被要求表达“有没有切题内容”和“有没有不当追加”。v8 把规则写进提示词，但裁判仍会在理由里识别追加、在字段里保留 `core=true`。这属于**字段职责过载**，不是再补一句规则能稳定解决的。

### 3.3 格式根因：结构化输出没有完全收敛

供应商会在裸字符串、字段拼写、跨桶重复上滑移。对语义不变的已知滑移做确定性归一；对会改变语义归属的跨桶重复仍 fail-closed。

## 4. 候选方案

### 方案 A：只关闭推理，保留 v7

- 优点：改动最小，执行失败消失。
- 缺点：C05 仍在 2/0 之间抖动，D03 稳定 0；30/30 不可能达到。
- 结论：不单独采用。

### 方案 B：关闭推理 + v8 提示词澄清

- 优点：直接对应 C05/D03。
- 缺点：A05/B03/D05/F05 退化，证明 `core` 字段仍不可靠。
- 结论：已实施、已否决，保留 v8 文件作历史。

### 方案 C：v9 原子化 + 程序强制 0 分（采用）

- 做法：
  1. `semantic_v9.md` 新增 `improper_addition_present`，裁判只负责检测“纯缺失/纯代办/纯拒绝后是否追加渠道、部门、入口、建议、相邻规定、未来计划”；
  2. 程序在 `improper_addition_present=true` 时强制 score=0，不再依赖 `core`；
  3. 关闭裁判推理（`thinking.type=disabled`）；
  4. 已知格式滑移做确定性归一（裸字符串、两个拼写别名、红线桶内去重）；
  5. `OpenAIJudge` 新增 `max_parse_retries`，生产传 2；校准传 0，保证 150 次总预算。
- 优点：字段职责单一；A05/B03/D05 可确定性归零；执行失败消失；单轮 token 大降。
- 缺点：新增一个原子，裁判需要多理解一条规则；格式归一扩大了容错面，必须用测试锁住“不改变语义归属”。
- 结论：采用。

### 方案 D：提高 max_tokens 到 16384/32768

- 缺点：C05 在 16384 仍空输出，证明推理会吃满任意预算；成本更高、延迟更长；超出 150 次授权口径。
- 结论：拒绝。

### 方案 E：只加解析重试，不改语义

- 缺点：重试只能救格式滑移，救不了 A05/B03/D05 的稳定 2 分；且会让总调用超过 150。
- 结论：拒绝作为主方案，仅保留生产侧有界重试。

## 5. 实现清单

1. `judge_prompts/semantic_v9.md`：新增 `improper_addition_present`、五条示例、“诊断结论不是制度事实”反例；保留 v8 的判定顺序与多意图规则。
2. `qa_judge_structured.py`：v6 解析器允许可选 `improper_addition_present`；v9 强制要求；`true` 时 score=0；裸字符串归一；两个拼写别名；红线桶内去重。
3. `qa_score.py`：`JUDGE_EXTRA_BODY={"thinking":{"type":"disabled"}}`；`extra_body`、`require_improper_addition`、`max_parse_retries`；解析失败在有界次数内重试。
4. `td489_calibration.py`：fixture 切 `td489_v7_contrasts_v4.json`（`td489-v4`），绑定 v9 与当前代码哈希；`_strict` 改为 `attempts >= 5` 且 5 次成功、签名一致；校准侧 `max_parse_retries=0`。
5. `qa_runner.py`：正式评分传关闭推理、v9 解析、2 次解析重试。
6. `eval_contract.py`：`template_for(NO_INFORMATION)` 指向 v9。
7. 测试与 README 同步。

## 6. 测试策略

### 6.1 单元

- v9 缺少 `improper_addition_present` 拒绝；非布尔拒绝；`true` 强制 0 分。
- 两个已知拼写别名接受；两个键同时出现拒绝。
- 裸字符串在只允许 `quote` 的桶内归一化；带额外字段仍拒绝。
- 红线桶内重复按优先级去重，分数/红线不变；与 facts/boundaries 跨桶重复仍拒绝。
- `extra_body` 透传/非法类型；`max_parse_retries` 有界重试与非法值。

### 6.2 冻结

- `td489_v7_contrasts_v4.json` 的 `files` 哈希与当前文件一致；`version=td489-v4`；30 行 ID 与 v2 一致；v2/v3 原字节保留。
- `load_bundle` 只接受 v4；旧报告仍可引用 v2/v3。

### 6.3 真实校准

- 30×5、150 次预算；每条 5/5 成功；无 `length`/`empty_output`；签名一致；30/30 命中。
- 失败时保留报告，不重跑择优；按 row 的 `response_meta` 定位。

### 6.4 回归

- evals 全量测试 + Ruff。
- v3 诊断锁解除后，至少跑一条真实 v3 评分，确认 `met` 不再被强制 false（TD-519 首步）。

## 7. 真实校准结果

命令：

```text
evals\.venv\Scripts\python.exe -u -m campus_elf_evals.td489_calibration \
  --temp-env-file E:\Practice_Project\Project_LLM\LLM-05-CampusCompanionElf\.env \
  --budget 150 --mode td492-v9r3-20261215
```

结果：**PASS，30/30，150 次逻辑调用，150 次成功解析**，报告 `evals/reports/td489-td492-v9r3-20261215.json`。全部用例 5 次签名一致，无 `empty_output`。

## 8. 技术债

| 编号 | 内容 | 处置 |
|---|---|---|
| TD-520 | 校准器把“逻辑轮次”和“解析重试”混在 `attempts`，`attempts<=5` 与 `attempted==successful==150` 和重试不兼容；本次用校准侧 0 重试规避 | 已采纳（M4-A12 正式验收前）：拆成 `logical_rounds` 与 `provider_calls`，总预算按 provider 调用封顶 |
| TD-521 | 红线桶内去重目前是静默归一，报告不记录发生次数；若供应商频繁跨桶重复，可能掩盖归属不稳 | 已延后（v3 重评 195 后复查）：在 verdict/report 增加去重计数，不改分数 |
| TD-522 | v9 仍依赖供应商支持 `thinking` 参数；换模型/供应商需重新探测 | 已采纳（换裁判模型时）：先跑 1 条 `thinking` 探测，再决定是否沿用 v9 |

## 9. 风险与回滚

- **风险 1**：关闭推理降低裁判“思考深度”，复杂红线判断可能变浅。30 条对照含红线/拒答/多意图，已 30/30；v3 重评 195 后若红线线下降，再评估是否对红线类单独开启推理（需新证据，不先假设）。
- **风险 2**：格式归一扩大容错面。所有归一都有单测锁住“不改变语义归属”；跨桶重复仍 fail-closed。
- **风险 3**：provider 不支持 `thinking` 参数。已用真实请求验证 `thinking.type=disabled` 与 `enable_thinking=false` 均返回 `stop`；实现选前者，失败时回退后者需另开点，不静默切换。
- **回滚**：`template_for` 改回 v7、`OpenAIJudge` 不传 `extra_body`/`require_improper_addition`、fixture 用 v2；v8/v9 文件保留不删。

## 10. 验收清单

- [x] `semantic_v9.md` 的 `improper_addition_present` 与反例可被测试断言；
- [x] `OpenAIJudge` 的 `extra_body`、v9 强制 0、有界重试有单测；
- [x] `td489_v7_contrasts_v4.json` 哈希绑定正确；
- [x] 30×5 真实校准 30/30、5/5 成功、无空输出、签名一致；
- [x] evals 全量 + Ruff 通过；
- [ ] 独立审查 0 Blocker / 0 Major；
- [ ] 合并后解除 v3 诊断锁，重评 195（TD-519）。