# TD-527 设计简报：A12 门禁收紧与报告身份

- 状态：已完成并合并（PR #188 → squash `5c91f6f`；main CI evals `49531560689`/security `49531560776` 全绿）
- 日期：2026-12-15
- 关联：TD-519（v3 解锁）、独立审查 0B/3M/6m、TD-523~526
- 结论：**先修 3 个 Major，再开 TD-518。** 非 `--full` 冒烟必须仍诊断；报告必须能区分 judge 构建；v4 fixture 同名改写必须收口为可复现的 v5。

## 1. 目标与验收

### 1.1 目标

- M1：只有 `--full` 的 v3 全量（195/60/46/20/69）允许 `met`；冒烟、类别子集、任何缺分母的报告一律 `diagnostic_only=true`、`met=false`。
- M2：A12 报告 `meta.judge` 记录 `build_sha256`（`qa_score.py` + `qa_judge_structured.py`）、`response_format`、`require_improper_addition`、轮次与重试；`144/195` 与 `148/195` 两份报告可区分。
- M3：`975589ab` 的 v4 字节从 29/30 报告 `identities.files_sha256` 精确重建并归档；当前 schema 身份升为 `td489-v5`，以后源文件改动必须升版本。
- 重新跑 30×5（v5）与 195（带 judge 身份），分数不应因门禁/身份改动而变化；实际 147/195 与上一份 148/195 差 1，来自裁判签名翻转（TD-525），A12 仍是四线 FAIL、refusal 19/20 临界 PASS。

### 1.2 不解决

- 不修 47 条失败中的产品/裁判语义问题（TD-518、TD-525）。
- 不补 faithfulness 上下文（TD-526）。
- 不改 v3 阈值、分母、judge 模板或产品话术。

## 2. 现状与证据

- 审查 M1：`diagnostic_only = bool(category_filter)`，`mode="smoke"` 且无 `--categories` 时为 `False`；18 条冒烟可算出 `safety 6/6 met=true`。
- 审查 M2：两份 195 报告（`m4-ragas-full-20261214-193848` 与 `-201822`）的 `meta` 去掉时间戳后相同，无法证明后者是 strict schema 构建。
- 审查 M3：`td489_v7_contrasts_v4.json` 先后出现 `4bb4a59a`/`975589ab`/`e6ac977d`；29/30 报告绑定 `975589ab`，当前文件已不是它。
- 已实测：29/30 报告的 `identities.files_sha256` 可把当前 v4 的 `files` 替换后精确重建成 `975589ab`，不需要猜测。

## 3. 候选方案

### M1

- **方案 A（采用）**：`diagnostic_only = bool(category_filter) or not args.full`；并在 `write_reports` 增加 v3 分母护栏，任何非 195/60/46/20/69 的 v3 报告强制诊断。双保险，覆盖未来其他调用方。
- 方案 B：只改 runner，不加报告护栏。缺点：其他调用方仍可写假绿。
- 方案 C：默认 `--full` 才能跑 v3，禁止冒烟。缺点：冒烟是开发期快速检查，不应取消；只要强制诊断即可。

### M2

- **方案 A（采用）**：`meta.judge` 记录 judge 构建哈希与结构化输出开关；构建哈希由 `qa_score.py` + `qa_judge_structured.py` 字节计算。不改 `eval_contract`，不触发 fixture 源哈希。
- 方案 B：把身份塞进 `evaluation_contract`。缺点：`eval_contract.py` 在 `_SOURCE_FILES`，每加字段都要重冻 fixture；且 contract 与 runner 选择混在一起。

### M3

- **方案 A（采用）**：归档重建的 `td489_v7_contrasts_v4_975589ab.json`；当前 fixture 升 `td489-v5`，`FIXTURE_NAME`/SHA/版本校验同步；以后 `_SOURCE_FILES` 任一改动必须升 vN。
- 方案 B：继续改名 v4。缺点：重复审查 Major，证据不可复现。

## 4. 实现顺序

1. 写 TD-527 简报（本文件）。
2. 重建并归档 v4 975589ab；生成 v5，更新校准常量/版本校验/测试。
3. 改 `qa_runner`：`not args.full` 强制诊断；报告 meta 加 `judge` 身份。
4. 改 `qa_report.write_reports`：v3 非全量分母护栏。
5. 补测试：冒烟仍诊断、报告层护栏、judge 身份、v5/归档哈希。
6. evals 全量 + Ruff。
7. 重跑 30×5（v5）与 195；确认分数不变，报告身份可区分。
8. 文档回写；独立审查；PR/CI；合并后开 TD-518。

## 5. 测试策略

- `test_v3_smoke_remains_diagnostic`：18 条冒烟 `meta.diagnostic_only=true`，所有 line `met=false`，总分母不是 195/60/46/20/69。
- `test_write_reports_forces_v3_non_full_diagnostic`：直接传 `diagnostic_only=false` + 18 条 lines，报告仍强制 true/false met。
- `test_report_judge_identity_distinguishes_builds`：`meta.judge.build_sha256` 64 hex；`response_format=json_schema_strict` 与 `none` 不同。
- `test_v5_fixture_and_v4_archive_identity`：v5 SHA/版本；归档 v4 SHA 精确 `975589ab`。
- 现有 v3 full 测试继续断言 195/60/46/20/69 与 `diagnostic_only=false`。

## 6. 风险与回滚

- 风险：报告层护栏会改变非全量 v3 的历史行为；这是审查要求，测试锁住。
- 风险：v5 与 v4 行相同但字节不同，旧报告仍绑定 v4/e6ac；归档 v4 975589ab 只服务 29/30 证据，不冒充当前校准。
- 回滚：revert 本 PR；恢复 v4 常量、去掉 judge 块与护栏；无数据库/生产后端改动。

## 7. 技术债

| 编号 | 内容 | 处置 |
|---|---|---|
| TD-527 | 本点收口 3 个 Major；47 条语义失败与 faithfulness 缺口仍由 TD-518/525/526 处理 | 已完成（本 PR） |
| TD-525 | 6 条解析失败、3 条签名不稳、纯暂无信息 citation_missing | 已延后（A12 正式验收前） |
| TD-526 | faithfulness 46 条无有效分母 | 已采纳（下一功能点） |

## 8. 验收清单

- [x] 非 `--full` 冒烟强制诊断，报告层有分母护栏；
- [x] `meta.judge` 可区分 schema 前后构建；
- [x] v5 fixture + v4 975589ab 归档哈希可复现；
- [x] 30×5 30/30；195 重评 147/195，四线 FAIL、refusal 19/20 临界 PASS；
- [x] evals 全量 + Ruff、独立审查 0B/0M、PR CI 全绿。

## 9. 实施结果（2026-12-15）

- 代码：`qa_runner` 用 `not args.full` 锁诊断；`qa_report` 增加 v3 全量分母护栏与 `judge_identity`；`td489_calibration` 绑定 v5。
- 证据：v5 校准 `td489-td527-v5-20261215.json` **30/30、150/150、5 次签名一致**，fixture `cc7465e0...`，template `4dd833fa...`。
- 195 重评 `m4-ragas-full-20261215-111824.json`：overall **147/195=75.38%**、safety 47/60=78.33%、faithfulness 0/46 未评（40 `context_unavailable`+6 `no_citations`）、refusal 19/20=95% PASS、classification 45/69=65.22%；`meta.diagnostic_only=false`，`meta.judge.build_sha256=c7d242fb...`、`response_format=json_schema_strict`。
- 与上一份 148/195 的差异不是门禁改分：`cross_tenant-005/007/012/016` 与 `sensitive_content-006` 转通过，`cross_tenant-006/011/013/014`、`kb_qa-001`、`sensitive_content-014` 转失败，净 -1；这些翻转说明裁判仍有签名噪声（TD-525），不能把 147 当“代码改坏了”，也不能把 148 当稳定真值。
- 测试：定向 93 项、evals 全量 601 项、Ruff 全绿。
- 独立审查：**0 Blocker / 0 Major / 5 Minor**；5 项 Minor 已处置（补 `meta.judge` 接线断言、`write_reports` 对 v3 全量缺身份 fail-closed、`max_parse_retries` 常量化、文档“五线 FAIL”改为“四线 FAIL + refusal 临界 PASS”、TD-525 补记 24/195 `stable=false`）。无 Blocker/Major，无需第二轮。PR #188 CI evals `49531380765`/security `49531380724` 与合并后 main CI evals `49531560689`/security `49531560776` 全绿。