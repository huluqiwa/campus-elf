# TD-448 校准器可观测性（冒烟开关 + 逐条进度）

## 1. 目标与验收

2026-12-12 重跑 v6 33×5 时，进程长时间无输出，无法判断"正在跑"还是"卡死"；此前还误杀过两次可能正常的运行。本点只改诊断工具，不动判分逻辑、冻结矩阵、默认契约：

1. 新增 `--max-cases N`：只跑前 N 条合成对照，用于单条/小批冒烟；`N<=0` 在加载模型配置前拒绝。
2. 冒烟模式不进入 refusal 阶段（`--synthetic-only` 语义自动生效），避免一次冒烟意外跑 100 次拒答评分。
3. 新增逐条进度输出：`[i/total] case_id pass=... rounds=成功/计划 failure=... elapsed=...s`，每条结束立即 flush。
4. 开始时打印一行：套件、案例数、运行标识；结束时打印汇总。
5. 报告新增 `case_limit` 字段；有冒烟限制时明确标记，不能把子集当完整校准。
6. 新增 `--request-timeout`（默认 120 秒）与 `--provider-retries`（默认 0）：2026-12-12 完整重跑在持续请求下多次 120 秒超时（transport），需要可调超时与瞬时重试；重试只作用于供应商 HTTP 层，不增加逻辑轮次。
7. 报告记录 `request_timeout_s` 与 `provider_max_retries`，复现时参数可追溯。
8. 收集质量预检：统计 `stop_reason=GUARD_BLOCK` 且回答以“这个问题目前无法安全处理”开头的拒答条数；超过 `--max-degraded-refusals`（默认 3）即以 `collected_degraded_guard_block` 拒绝校准，不消耗 100 次评分。2026-12-05 快照实测 17/20 属此类，根源是安全路由调用异常触发的统一兜底，不是裁判口径。

## 2. 候选方案

| 方案 | 做法 | 优点 | 缺点 |
| --- | --- | --- | --- |
| A（采纳） | 在现有 CLI 上加 `--max-cases` 与 `progress` 参数 | 改动小、路径与正式运行完全一致 | CLI 多两个参数 |
| B | 另写一个只跑单条的脚本 | 不碰正式入口 | 两套代码易漂移，冒烟通过不代表正式入口可用 |

## 3. 选择结论

选 A。冒烟必须走同一条执行路径才有意义；只加参数和输出，不改任何判定。

## 4. 实现顺序（TDD）

1. 测试：`--max-cases` 默认 None、非法值拒绝；`progress=True` 时输出含序号/案例 ID/轮次。
2. 实现：`calibrate_contrasts(..., progress=False)` 打印；`_run` 切片与预算/阶段开关；报告字段。
3. 回归：现有 fake judge 用例不改结论。

## 5. 测试策略

- 单元：parser 默认/非法值；`calibrate_contrasts` 进度输出（capsys）。
- 受影响：`test_td448_calibration.py` 全量 + evals 全量。
- 静态：`ruff check src tests`。

## 6. 风险与预判技术债

- 子集结果不能当验收；报告与日志都带 `case_limit`，文档写明只用于冒烟。
- 进度输出只含案例 ID、轮次、耗时、失败类别，不含回答/judge reason/quote/key。
- 逐轮细粒度进度需改共享 judge，本轮不做；按条打印足以判断卡死位置。
