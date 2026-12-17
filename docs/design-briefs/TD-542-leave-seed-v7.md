# TD-542 评测种子补请假事实与 TD-489 v7 fixture 迁移

- 日期：2026-12-17
- 任务号：TD-542（关联 TD-489、TD-525、TD-496；不做 TD-539）
- 状态：已获用户确认「按你说的做」；不改金标 `evals/cases/**`，仅补示例知识库并迁移校准身份

## 1. 目标与验收

问题来源：`docs/evals/M4-A12-failure-audit-2026-12-15.md` §4 与 TD-542。`leave_navigation-011`（请假在哪里提交？）金标要求`填写表单提交`并引用`学生请假管理办法#申请要求`，但 `evals/fixtures/sample_kb.md` 的该节没有表单提交事实；同类缺口还存在于 010（被拒/重新申请）、012（请假记录查看）、015（天数计算）。

验收口径：

1. 在 `evals/fixtures/sample_kb.md` 的《学生请假管理办法》对应小节补齐 **010/011/012/015** 金标所需事实（同时自然支撑 001/014 的「本人提交」表述），不改 `evals/cases/*.jsonl`、不改 any 金标/红线/契约/模板。
2. 因 `sample_kb.md` 被 TD-489 v6 fixture 的 `files` 清单绑定，新增 v7 fixture 并更新当前校准器身份；v6 及更早 fixture 字节不变。
3. 新增/更新离线测试验证种子事实覆盖与 v7/v6 身份；运行 evals 全套离线测试、Ruff、`check_eval_cases.py`。
4. 运行 TD-489 v7 真实校准（33 条×5=165 次逻辑调用，预算不变，使用根 `.env` 的 `TEMP_*`），记录真实结果；若外部失败则如实报告，不伪造通过。
5. 回写 `evals/README.md`、`docs/test-plan.md`、`docs/tech-debt.md`、`docs/handoff.md`、`README.md`、`docs/review-log.md`。

## 2. 候选方案（≥2）

### 方案 A（采用）：原地补 `sample_kb.md` + 新 TD-489 v7 fixture

- 做法：给《学生请假管理办法》的申请要求/状态与撤回/审批人三节补真实规则句；不改 cases；复制 v6 fixture 行数据不变，仅更新 `version`、`files["fixtures/sample_kb.md"]`、新文件哈希、校准器常量/版本校验与测试；v6 原文件保留；真实重跑 33×5 校准。
- 优点：最小改动；不触碰金标；产品代码零改动；旧 v6 fixture 字节与旧报告保留；校准器仍执行严格源文件指纹校验。
- 缺点/成本：`sample_kb.md` 在路径上被覆盖，历史 TD-489 v6 复现需 checkout 旧 commit（但 v6 fixture 字节仍在）；需 165 次真实模型调用。
- 风险：新增事实若过宽可能影响其他用例/检索排序；措辞限定在既有金标期望要点内，不改章节标题/锚点。

### 方案 B（不采用）：另建 `sample_kb_v2.md` 并切换 runner 读取路径

- 做法：保留旧种子文件，新建 v2 种子并让 `qa_runner`/TD-489 改读新路径。
- 优点：旧种子字节在 HEAD 仍可直接读取。
- 缺点：需要改 runner、收集契约/身份清单与多处路径；`sample_kb.md` 已承担唯一示例知识库角色，仓库既有做法是 fixture 版本化而非种子多版本；改动面明显更大。

### 方案 C（拒绝）：修改 `evals/cases/leave_navigation.jsonl` 金标去掉缺口断言

- 用户已明确拒绝「改标准答案」；会让评测放弃合理事实要求，并改变 `td488_no_information_v3.json`/manifest 绑定的 case 哈希与 overlay，不采用。

## 3. 选择结论

采用方案 A。原因：用户确认的是「补题库，不改标准答案」；最小影响面且保持 TD-489 的源文件身份链；v6 字节与历史报告保留。需要修改的是评测种子与 TD-489 身份，不涉及产品运行时/spec 需求变更，不需要改 `docs/spec.md`/`design.md`。

**范围排除**：TD-539 的占位电话清理（`（示例：0000-0000000）`）不在本次改动内，避免把无关种子清理混入本单；TD-539 继续留待后续版本处理。

## 4. 实现顺序与 TDD 清单

1. **数据层（种子）**：在 `evals/fixtures/sample_kb.md` 中：
   - `### 审批人` 开头补「请假天数按申请填写的起止日期计算，审批按以下天数分档。」
   - `### 申请要求` 补「请假申请由学生本人按要求填写请假表单后提交，不能由他人或 AI 代为提交。」「特殊情况可联系班主任或辅导员协助办理。」
   - `### 状态与撤回` 补「请假申请记录中可查看申请状态、审批人和拒绝理由。」「申请被拒后，可查看拒绝理由和审批人，与班主任或辅导员沟通，并按学校流程重新提交申请。」
2. **测试先行**：在 `evals/tests/test_td489_calibration.py` 更新 v7 身份断言（保留 v6/v5/v4 归档哈希），并新增种子事实覆盖测试（按小节断言 010/011/012/015 关键词，且不改 cases）。
3. **身份层**：从 v6 复制生成 `evals/fixtures/td489_v7_contrasts_v7.json`（行数据不变、版本 `td489-v7`、仅更新 sample_kb 哈希），计算新 SHA；更新 `td489_calibration.py` 的 `FIXTURE_NAME`/`FIXTURE_SHA256`/版本校验；`.gitattributes` 为新 fixture 加 `-text`；不覆盖 v6。
4. **绿测与门禁**：运行 evals pytest 全量、Ruff、`scripts/check_eval_cases.py`。
5. **真实校准**：`evals/.venv/Scripts/python.exe -u -m campus_elf_evals.td489_calibration --temp-env-file <仓库根 .env> --budget 165 --mode td542-v7-20261217`，保留报告于 `evals/reports/`（不改旧报告）。
6. **文档与审查**：回写 README/test-plan/tech-debt/handoff/review-log，做独立审查后提交 PR。

## 5. 测试策略

- 单元/契约（离线）：`evals/tests/test_td489_calibration.py` 断言 v7 文件哈希/版本/33 行/18 应过；v6/v5/v4 字节不变；v7 行等于 v6 行；缺源文件哈希/改字节/篡改字段仍拒绝；新增种子事实覆盖断言。
- 用例完整性：`scripts/check_eval_cases.py` 通过（cases 未改，数量/字段不变）。
- 静态：`evals/.venv/Scripts/ruff.exe check src tests scripts`（在 evals 目录）。
- 真实校准：TD-489 v7 33×5=165 次逻辑调用；不运行全量 195 条真实收集（本轮只迁移评测种子与校准身份，且不宣称 A12/M4 达标）。
- 真实业务场景：不涉及产品运行代码，无后端场景改写；`leave_navigation-011` 的端到端重收留待下一轮 A12 收集验证。

## 6. 预判技术债

- 本轮不补跑完整 195 条真实收集，因此不能在文档中宣称 `leave_navigation-011/010/012/015` 已实际通过；仅完成种子事实补齐与校准 fixture 迁移。登记/更新 TD-542 状态为「实现完成，待下一轮真实收集验证」。
- TD-539 仍延后，不随本单处理。
- 种子与金标之间仍无自动化语义一致性检查（仅关键词覆盖测试），后续如需强化可评估规则化断言。

## 7. 高风险确认

不涉及认证、租户隔离、权限、状态机、删除、发布、加密或生产 AI 护栏；仅影响离线评测 fixture 与校准身份。用户已明确确认按此方案执行，直接编码。
