# TD-491 — judge 响应元数据观测（空输出诊断）

状态：2026-12-15 新建。TD-517 的第 1 个子点；只补观测，不改判分语义、不加重试、
不扩大输出预算、不改产品代码。

## 1. 目标与验收

TD-489 的一次真实校准有 4 条空输出、1 条评分不稳，报告只能给出
`empty_output` / `parser_other`，无法区分“输出预算耗尽、供应商过滤、兼容行为、
网络截断”。本点给每次 judge 逻辑调用记录白名单元数据，供下一次真实校准定位根因。

| 编号 | 验收 |
|---|---|
| OBS-A1 | 每次逻辑调用记录：有限 `finish_reason` 枚举（stop/length/content_filter/tool_calls/function_call/other/null）、prompt tokens、completion tokens、正文是否为空；传输失败无响应时后三者按 `None` 记录，不伪造 0 |
| OBS-A2 | 成功、解析失败、传输失败三条路径都带元数据；失败轮次也计数，不能被吞掉 |
| OBS-A3 | 只写白名单字段；不保存模型正文、reason、Key、Base URL、原始异常、请求 ID |
| OBS-A4 | 不增加重试、不改 `max_tokens`、不改 temperature/seed/并发、不改 v7 模板或冻结 fixture |
| OBS-A5 | 旧报告不重写；新字段只出现在新执行报告；A12 报告与 TD-489 报告都能读到该字段 |
| OBS-A6 | 元数据类型校验 fail-closed：token 必须是 `int >= 0` 或 `None`；`finish_reason` 不在枚举内归 `other`，无响应归 `None`；未知结构不得静默丢弃 |

## 2. 候选方案

### A：在 `JudgeVerdict` 上挂每轮元数据（推荐）

新增 `JudgeResponseMeta` 值对象，`JudgeVerdict.round_response_meta` 保存本轮所有
逻辑调用的元数据；`qa_score.OpenAIJudge.score_case` 在拿到 response 后立即提取，
成功/解析失败/传输失败都追加。报告序列化只输出白名单字段。

优点：与现有 attempts/round_signatures 同源，能精确对应“第几轮空输出”；
不需要额外日志通道；不保存正文。成本：改 dataclass、报告 schema 与测试。
风险：不同 SDK 的 `usage`/`finish_reason` 可能缺失，必须按 `None` 处理。

### B：在 provider 客户端外面包一层日志

优点：不动 judge 数据结构。缺点：日志与 case/轮次难以稳定关联，容易把正文或
异常写进日志；报告无法原子复现。拒绝。

### C：单独写一个探测脚本，重放空输出 case

优点：不改生产评分代码。缺点：需要再次调用模型，且无法证明与真实评分同路径；
本点明确不补跑。拒绝。

## 3. 决策与实现顺序

选 A。顺序：

1. 新增 `JudgeResponseMeta` 与 `JudgeVerdict.round_response_meta`，默认空元组，
   保持旧构造调用兼容。
2. `score_case` 提取元数据：优先读 `choices[0].finish_reason` 与 `response.usage`；
   空 choices/缺字段/类型不符按 `None`，不抛异常影响判分。
3. 报告：A12 的 `judge` 块与 TD-489 的 row 增加 `response_meta` 列表；
   `_report_safe` 的字段白名单同步，类型校验 fail-closed。
4. 测试：fake provider 覆盖 stop/length/content_filter/other/无 usage/空 choices/
   解析失败/传输失败；断言报告有元数据、无正文、无 Key；旧报告字节不变。

## 4. 测试策略

- 单元：`JudgeResponseMeta` 类型校验；token 非法值归一；finish_reason 未知归 other。
- 集成：fake provider 五轮 → `score_case` → 报告；成功/空输出/解析失败/传输失败
  四条路径都断言 `response_meta` 长度与 attempts 一致。
- 回归：现有 `test_qa_judge_structured.py`、`test_td489_calibration.py` 全量。
- 不跑真实模型；真实校准留到 TD-492 之后，按 TD-517 的 30×5 预算执行。

## 5. 技术债与风险

- 本点只提高可诊断性，不保证空输出会消失；若下一次校准仍空输出，按
  finish_reason/usage 证据再决定“有界重试/预算调整/供应商兼容”方案。
- `usage` 缺失时不能推断 token 用量；报告只能写 `None`，不得用正文长度冒充。
- 不把元数据写进 `reason` 或用户可见文本；报告隐私声明保持
  `judge_reason_persisted=False`。