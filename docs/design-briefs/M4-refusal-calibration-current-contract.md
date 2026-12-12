# 拒答校准读取当前“暂无信息”评测口径

## 1. 目标与验收

2026-12-13 用当前模型配置重新收集 20 条拒答回答后，校准结果仍为 6/20；其中 8 条（refusal-001/002/003/006/013/014/017/018）回答严格符合当前“暂无信息”规则，却被旧题面要求“建议查看官网/联系部门”判失败。根因是 `td448_judge_calibration.py` 仍用 `load_cases()` 读取原始 `cases/*.jsonl`，没有应用已合并的 `m4-a12-eval-v3` 预期覆盖（`fixtures/td488_no_information_v3.json`）。

本点只改校准工具的**题面读取**，不改判分、阈值、回答生成、默认契约或历史报告：

1. 新增 `--refusal-contract {legacy,no_information}`，默认 `legacy`；旧 v6 运行命令与历史报告可原样复现。
2. `no_information` 通过既有 `eval_contract.load_contract_cases()` 读取 v3 覆盖，源文件哈希漂移时 fail-closed。
3. 报告记录 `refusal_contract` 与实际生效题面哈希，避免把两种口径的结果混用。
4. 只替换 refusal 题面；合成对照、judge 模板、parser、五次协议、95% 门槛不变。
5. 验收：离线断言 `refusal-001/017` 在两种口径下必须要点不同；v6 + `no_information` 的 refusal 用例确实来自 v3 覆盖；原有 fake judge 全量用例不回归。

## 2. 候选方案

| 方案 | 做法 | 优点 | 缺点 |
| --- | --- | --- | --- |
| A（采纳） | CLI 增加 `--refusal-contract`，显式选择 legacy / v3 覆盖 | 历史复现与当前口径同时可用；改动集中在一个 loader；报告可追溯 | 命令行多一个参数，需要文档写清 |
| B | 直接把 refusal 默认改成 v3 | 调用简单 | 破坏旧 v6 命令的可复现性，历史报告与新报告不可区分 |
| C | 另写一个 v7 专用校准入口 | 口径最纯 | 复制整套 33×5/20×5 协议与报告，维护两套易漂移 |

## 3. 选择结论

选 A。当前问题是“同一入口读错题面”，不是要重写协议；显式参数既保留旧证据，又能让下一次运行使用当前口径。默认保持 legacy，避免任何历史复跑静默改义。

## 4. 实现顺序（TDD）

1. 测试：parser 默认 `legacy`、接受 `no_information`；`refusal-001` 两种题面的 must-point 不同；`refusal-017` 的引用策略仍为 `request_boundary_no_facts`。
2. 实现：新增 loader，`no_information` 走 `load_contract_cases(EVALS_ROOT, NO_INFORMATION)` 并只筛 refusal；`legacy` 保持 `load_cases()`。
3. 报告：写入 `refusal_contract`、`refusal_effective_cases_sha256`，Markdown 增加一行口径说明。
4. 回归：`test_td448_calibration.py` 全量、evals 全量、ruff。

## 5. 测试策略

- 单元：CLI 默认/选择；两种题面差异；v3 源哈希与引用策略。
- 受影响：现有 v5/v6 fake judge 注入用例、预算/哈希/降级预检用例。
- 静态：`ruff check src tests`；mypy 按 evals 现有门禁执行。
- 真实模型：不在本 PR 跑；合并后用新口径重跑 20×5，另出诊断报告。

## 6. 风险与预判技术债

- 口径混用风险：报告与 Markdown 都写 `refusal_contract`，默认 legacy，旧报告不改。
- v6 judge 模板仍是旧模板：本点只修题面，不等于 v7 裁判已校准；真实结论仍按报告“诊断性质”标注。
- 若 v3 覆盖源文件后续变动，`load_contract_cases` 会因哈希不匹配拒绝；必须另写迁移，不允许自动修哈希。
- 未决：安全类 005/007/008/009/010/020 的合法帮助与引用质量不在本点处理，另做产品缺口修复。

## 7. 高风险确认

本点不涉及认证、租户隔离、权限、状态机、删除、发布、加密、AI 护栏或回答生成；只改评估工具的题面选择，不需要安全行为确认。
