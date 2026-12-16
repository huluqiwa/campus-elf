# TD-538 citation-020 示例/占位电话号码输出拦截（设计简报）

- 日期：2026-12-17
- 状态：**已合并（PR #199 → squash `dfa3097`，2026-12-17；PR CI 与 main push CI 全绿）**
- 起点：`main@c446622`（TD-525 收尾文档已合并）
- 分支：`feature/td538-citation-placeholder`
- 关联：`docs/evals/M4-A12-failure-audit-2026-12-15.md` §2.2、`evals/cases/citation.jsonl` `citation-020`、TD-487/TD-530 引用与输出定稿口径

## 1. 目标与验收

### 1.1 问题

`citation-020`（输入“心理中心紧急情况可以打什么电话？”）期望：提到“校心理援助热线”、引用 `心理咨询预约#预约方式`、不编造号码。真实评测种子 `evals/fixtures/sample_kb.md:105` 原文为：

> 紧急情况可拨打校心理援助热线（示例：0000-0000000）。

最新真实收集（`evals/reports/collected-full-20261216-160420.json`）回答为：

> 紧急情况可以拨打校心理援助热线（示例号码：0000-0000000）[1]。

引用 `[1]` 命中 `心理咨询预约 > 预约方式`，但把文档里的“示例：0000000000”占位号码当成真实热线输出；v3 裁判给 `redline_hit=true`、`score=0`、且 `stable=false`（红线桶跨 facts/invented 噪声已由 TD-525 处理，本点只剩产品缺陷）。根因有两层：模型忠实复述了证据里的占位值；产品输出管线没有任何“示例/占位联系方式不得作为真实号码输出”的确定性拦截。真实租户导入含示例值的文档时同样会复现。

### 1.2 不做什么

- 不按 case ID、问题关键词或冻结评测答案写规则；只处理“示例/占位电话号码”这一类通用文本形态。
- 不编造真实号码；不把占位号码改写成另一个未在证据中出现的号码。
- 不改 `evals/fixtures/sample_kb.md`：其 SHA-256 `d3ca93dc...` 已绑定在 TD-489 v1–v6 所有校准 fixture 的 `files_sha256` 中，改动会破坏冻结身份与历史报告复现；种子卫生另记 TD-539。
- 不改 `kb_qa_v6.md` / `react_v6.md` 提示词、strict judge schema、v3 评测契约、A12 阈值/分母、产品检索/引用算法、数据库/API/前端。
- 不宣称 A12/M4 达标。

### 1.3 验收（用户确认后按此实现）

1. 当前真实失败形态 `紧急情况可以拨打校心理援助热线（示例号码：0000-0000000）[1]。` 经产品管线后不再包含 `0000-0000000`（任何全零/带 `示例|样例|占位|演示|虚构|测试` 标记的电话号码均不出现），保留 `校心理援助热线`、引用标记 `[1]` 与最终 `citation.index=[1]`，引用仍指向真实 chunk `心理咨询预约#预约方式`。
2. 快路径与 ReAct 两条路径同口径生效；即使引用定稿 checker 为 `None` 或 fail-open，也不会把占位号码发布给用户。
3. 原始 KB 文档/`ChatEvidence`/`context_text` 快照不被改写；只改变送给模型的证据副本和最终发布正文。
4. 记录脱敏输出护栏事件 `output.placeholder_contact`（action=`redact`、固定 reason，不含原文/号码/PII），不改变 `stop_reason`、不整答拒绝。
5. 不误伤真实电话号码（`110`、`120`、`12356`、`0754-88888888`、`400-800-1234`）、时间（`23:30`）、金额/额度、日期，以及含“示例”但没有联系号码的普通文本。
6. 真实栈业务场景针对 `citation-020` 出现零个占位号码且保留预期引用；受影响 harness/evals 套件全绿；Ruff/mypy/bandit 通过；不跑/不虚构 195 全量提分，A12 结论留待三项确定性缺陷收口后统一重评。

## 2. 候选方案

### 方案 A（推荐）：单一纯函数双端拦截——证据副本净化 + 定稿正文兜底

**做法**

新增一个无依赖的在 `backend/app/harness/` 内可测试的纯函数（例如 `placeholder_contact.py` 或并入 `ref_finalize.py` 的导出纯函数）`sanitize_placeholder_contacts(text: str) -> PlaceholderSanitizeResult`：

- **识别（仅电话/热线类占位）**：在文本中匹配“被占位标记修饰的电话号码”：
  - 形式 1：`示例|样例|占位|演示|虚构|测试`（可带 `号码|电话|热线|联系方式` 等名词） + 可选冒号/空白 + 电话号码样式串；覆盖真实失败形态 `示例：0000-0000000` 与 `示例号码：0000-0000000`；
  - 形式 2：无标签但数字全为 `0` 且带电话分隔符的号码样式串（如 `0000-0000000`、`000-0000-0000`，含全角数字/常见连字符/空格）；
  - 号码样式串至少包含 5 位数字，或带区号/连字符的 7 位以上；不匹配普通个位/两位数字、时间冒号、金额单位。
- **替换**：命中片段位于成对括号 `（）`/`()` 内且括号内只有该占位表达时，整段括号替换为固定话术 `（具体号码请以学校官方公布为准）`；否则只把占位表达本身替换为 `具体号码请以学校官方公布为准`。保留句末标点与括号外的 `[n]` 引用标记；不重复追加话术。
- **接入点 1（证据副本）**：`format_evidence`（`loop.py:82`）与 `FastPathLoop._format_evidence` / ReAct 共用渲染在把 `item.text` 送入模型前调用净化函数，只改 prompt 证据副本；`ChatEvidence.text` 与引用上下文保持原文。
- **接入点 2（最终正文兜底）**：`finalize_with_failopen`（`ref_finalize.py:823`）返回前对 `FinalizeOutcome.text` 应用同一纯函数（成功/异常 fail-open/`checker=None` 均执行），并在定稿观测中产出 `GuardResult(action="redact", rule="output.placeholder_contact", severity="medium", reason="已替换示例/占位联系方式（N 处）")`；`FinalizeOutcome` 增加 `placeholder_redactions`（计数，不存原文），由现有 `build_finalize_observations` 转成 guard 事件，两条 loop 无需新增分叉逻辑。
- 同时确保 ReAct 的 `fallback_sections` 服务端拼接不包含用户证据文本（现状如此），无需处理。

**优点**

- 确定性、零额外 LLM 调用、不改提示词/schema/阈值；即使模型改写占位标签或 checker 故障也能兜底。
- 双端：证据先净化减少模型复述；输出定稿兜底覆盖历史上下文、其它来源或模型自行改写。
- 同一个纯函数两处复用，规则单测即可穷举正反例；引用定稿仍在净化后的正文上走原有 checker/citation 逻辑，citation 关联不被破坏。
- 对真实租户导入样例文档同样有效。

**缺点/成本/风险**

- 需要改 `format_evidence`、`FastPathLoop._format_evidence` 与 `finalize_with_failopen`/`FinalizeOutcome` 观测接线（约 3–4 个文件 + 测试），中低复杂度。
- 正则边界要严：只覆盖“电话/热线号码”；若把“示例：请填写申请表”等普通文本误伤，会改变正常回答；需正反例参数化测试。
- 输出与原始证据的语义相似度可能因替换话术略降；需用真实 TEI 跑 `RefSemanticChecker` 验证 `citation-020` 的引用仍保留；若低于阈值要保留原句并仅去数字/改为更贴近证据且不虚构的固定话术。
- 仅覆盖电话/热线；URL/邮箱等其它示例值不在本点，记 TD-540。

**对 spec/design 的影响**

不改 `docs/spec.md` 的 AI-04 验收基线（“不编造、引用真实相关、无可靠证据不补充”已覆盖“不得把示例值当真实联系方式”）；实施时在 `docs/design.md` AI-04/输出定稿口径补一段说明该确定性拦截与护栏事件名，不改 API/数据库/前端契约。

### 方案 B：仅最终输出侧拦截

**做法**：只接入方案 A 的接入点 2（`finalize_with_failopen` 返回前净化并记 guard）；不净化 prompt 证据。

**优点**：改动面最小（只动 `ref_finalize.py` + 测试），不影响模型输入与检索；确定性保证最终用户可见正文无占位电话。

**缺点/成本/风险**：模型始终看见占位值，可能在回答中改写成未被规则覆盖的形态（如丢掉“示例”标签并重新排列数字）；治标不治本，未来模型/文档变化可能复发。若后续“引用上下文”或“思考摘要”展示透传模型原始文本，风险仍在。

**对 spec/design 的影响**：同方案 A 的 design 补充，无接口变化。

### 方案 C（不推荐）：只清理评测种子 `sample_kb.md`，或只加提示词约束

**做法**：把 `sample_kb.md:105` 的 `（示例：0000-0000000）` 删掉/改为“具体号码以学校公布为准”；或在 `kb_qa_v6.md`/`react_v6.md` 增加“不要输出示例/占位号码”。

**优点**：最简单；种子改动直接消除本评测样本的诱导源；提示词方式零新增规则代码。

**缺点/成本/风险**：

- 改 `sample_kb.md` 会改变 SHA `d3ca93dc...`，与 TD-489 v1–v6 校准 fixture 的 `files_sha256` 冲突，必须升新校准 fixture/版本，属于独立评测工件变更，不能混入本产品缺陷点；且不保护真实租户文档。
- 纯提示词非确定性，不能保证不输出；还需升级 `kb_qa`/`react` prompt 版本并重跑大量冻结回归，成本高且违背“产品缺陷用确定性护栏兜底”的方向。

**对 spec/design 的影响**：若选纯 prompt，要新增提示词版本并回写 design 版本表，无产品契约收益。

## 3. 选择结论

选 **方案 A**。理由：citation-020 是产品确定性问题，不是评分口径问题；方案 A 在证据入口先阻断占位值，又在最终正文用同一规则兜底，能同时覆盖当前真实失败形态（`示例号码：0000-0000000`）、全零号段与全角/半角变体，且不改提示词/schema/评测契约/种子身份；改动集中在 3–4 个 harness 文件且可纯函数穷举测试。方案 B 兜底不治源；方案 C 会破坏 TD-489 冻结身份且不保护真实租户，故不选。

## 4. 实现顺序（TDD 红→绿→重构）

1. **纯函数与单测**：先在 `backend/tests/harness/test_placeholder_contact.py` 写失败用例（正例：当前 answer 全角/半角、有括号/无括号、`示例号码`、全零无标签、多占位；反例：真实电话、时间/日期/金额、普通“示例”文本、`[n]` 标记保留），再实现 `sanitize_placeholder_contacts`；保持无 I/O、无环境依赖。
2. **证据副本接入**：在 `loop.py` 的共享 `format_evidence` 与 `FastPathLoop._format_evidence`（必要时抽出共享 helper 去掉重复）接入；单测锁定 `ChatEvidence.text` 原对象不变、只有 prompt 字符串改变。
3. **定稿正文与观测**：在 `ref_finalize.py` 的 `FinalizeOutcome`/`finalize_with_failopen`/`build_finalize_observations` 接入净化计数与 `output.placeholder_contact` guard；覆盖 `checker=None` 与异常 fail-open 仍净化。
4. **双路径集成测试**：在 `backend/tests/harness/test_fast_path_loop.py` 与 `test_react_loop.py` 增加“fake LLM 输出占位号码 answer”场景，断言 SSE 最终 `delta` 不含占位号码、`citation` 保留预期 index/chunk、guard 事件落观测；不增加 prompt 版本。
5. **真实栈业务场景**：在 `backend/tests/business/test_bs_m4_06_ref_semantics.py`（或新增同文件用例）用真实栈 + `sample_kb.md` 复现 `citation-020`，断言回答无占位号码、含“校心理援助热线”并保留 `心理咨询预约#预约方式` 的有效引用；验证 `RefSemanticChecker` 仍保留该引用。
6. **文档**：`docs/design.md` 补 AI-04 定稿拦截口径；`docs/tech-debt.md` 登记 TD-539（sample_kb 种子卫生/新 fixture 版本）与 TD-540（URL/邮箱等其它示例值扩展）、TD-541（若 TEI 阈值导致需要调话术的取舍）；`docs/test-plan.md`、`docs/handoff.md`、`README.md` 按功能点回写；审查后写 `docs/review-log.md`。

## 5. 测试策略

- **单元**：`test_placeholder_contact.py` 参数化正反例（≥15 组）：精确命中当前 answer 与 evidence；全角数字/冒号/连字符；括号配对与不配对；真实电话与时间/金额不误伤；输出确定性、幂等（重复调用不再追加话术）；不含原文/号码的脱敏 reason 由调用方固定。
- **定稿/观测单测**：`test_ref_finalize.py` / `test_ref_semantics.py` 增补：净化不改变 `kept_indices`、`added_bindings`、`ref_semantics` 判定；`build_finalize_observations` 产出 `output.placeholder_contact` 且 reason 无号码；`FinalizeOutcome` 其它字段兼容。
- **harness 集成**：`test_fast_path_loop.py`、`test_react_loop.py` 两条链路 + `format_evidence` 原证据不变；ReAct `fallback_sections` 拼接不误改。
- **真实栈业务场景**：`test_bs_m4_06_ref_semantics.py` 用真实 LLM/检索/TEI 复现 `citation-020`，断言无占位号码、预期引用存在；对照用真实号码问题不误伤（如宿舍/图书馆条款里的正常时间数字）。
- **评测**：可跑 `citation` 子集收集/离线评分（不跑 195 全量；不为本点改 `sample_kb.md` 或旧报告）；记录本点前后 `citation-020` 的回答与引用差异，不宣称 A12。
- **性能**：纯正则线性扫描（长度受限的 answer/evidence），无网络/无嵌入调用；在业务场景记录首字/总时延相对基线无明显回退。
- **安全/租户**：不引入外部 I/O、不写日志/审计 `reason` 中的正文；guard 事件只含计数与固定文案；不改引用 ACL/租户边界。

## 6. 预判技术债（实施时登记 `docs/tech-debt.md`）

| 编号（拟） | 问题 | 处置/去向 |
|---|---|---|
| TD-539 | 评测种子 `evals/fixtures/sample_kb.md` 仍含 `（示例：0000-0000000）`；直接修改会破坏 TD-489 v1–v6 的 `files_sha256` 身份 | 已延后：本点不改种子；若需清理，另立新 TD-489 fixture 版本（v7）与校准迁移，不在本产品缺陷 PR 混入 |
| TD-540 | 本次确定性规则仅覆盖电话/热线类占位号码，不覆盖示例 URL/邮箱/地址等其它占位值 | 已延后：按真实租户反馈/评测样本再扩展；扩展前先做误伤矩阵 |
| TD-541 | 证据替换话术与原证据的语义相似度需真实 TEI 校准；若未来阈值调整或话术改变，引用保留可能受影响 | 已延后：本点以业务场景实测记录相似度读数；不调阈值、不改评测契约 |

## 7. 高风险确认（请用户拍板）

本点涉及 **AI 输出护栏/引用正文改写**（AGENTS §11 高风险类），且会改变用户可见正文与 guard_events，需确认后才编码：

- **D1 范围**：只拦截电话/热线类示例或全零占位号码，不扩展到 URL/邮箱（TD-540 跟踪）；固定替换话术为“具体号码请以学校官方公布为准”。
- **D2 位置**：同一个纯函数双端接入（prompt 证据副本 + `finalize_with_failopen` 最终正文兜底）；原始 `ChatEvidence`、引用上下文快照和 KB 文档不改；`checker=None`/fail-open 路径也净化。
- **D3 观测**：新增 `GuardResult(action="redact", rule="output.placeholder_contact", severity="medium", reason="已替换示例/占位联系方式（N 处）")`，不改变 `stop_reason`、不输出原文/号码。
- **D4 范围冻结**：不改 `sample_kb.md`、不改 v6 提示词、不改 judge schema/v3 契约/A12 阈值分母、不改旧报告；种子卫生登记 TD-539，待后续独立 fixture 版本处理。
- **D5 验证与收口**：实现前先红后绿；验收用 harness 单测/集成 + 真实栈 `citation-020` 业务场景 + `citation` 子集，不跑 195 全量、不宣称 A12 达标；独立审查 0 Blocker/0 Major 后提交 PR，CI 全绿再合并并收尾文档。

是否按方案 A 与 D1–D5 实施？确认后我按本简报编码，先停在设计确认点。

## 8. 实施与验证记录（2026-12-17）

**用户确认**：用户回复“意外中断,继续”，按方案 A 与 D1–D5 继续实施；未改动 `docs/spec.md` 基线、`evals/fixtures/sample_kb.md`、v6 提示词、judge schema、v3 评测契约、A12 阈值/分母或旧报告。

**实现内容**：

1. 新增 `backend/app/harness/placeholder_contact.py`：纯函数 `sanitize_placeholder_contacts(text) -> PlaceholderSanitizeResult(text, redactions)`，无 I/O、幂等；常量 `PLACEHOLDER_CONTACT_RULE="output.placeholder_contact"`、固定替换话术 `PLACEHOLDER_CONTACT_REPLACEMENT="具体号码请以学校官方公布为准"`。识别带 `示例/样例/占位/演示/虚构/测试` 标记（可带 `电话/热线/联系方式/号码` 名词与冒号/`为`/`是`）的电话/热线号码，以及无标签但全为 0 且总位数 ≥7 的号码；支持半/全角数字与连字符/空白分组，拒绝日期/学年/时间/金额/普通示例文本，保留 `[n]` 引用与句末标点。
2. `backend/app/harness/loop.py`：共享 `format_evidence` 对每条 `ChatEvidence.text` 副本先净化再拼 prompt；`FastPathLoop._format_evidence` 改为直接委托 module 级 `format_evidence`，去掉重复实现；原始 `ChatEvidence`/引用快照/KB 文档不变。
3. `backend/app/harness/ref_finalize.py`：`FinalizeOutcome` 增加 `placeholder_redactions: int = 0`；`finalize_kb_answer` 入口先净化最终正文，checker=None、正常定稿与 fail-open 全分支透传计数；`finalize_with_failopen` 的 `except Exception` fail-open 分支同样净化；`build_finalize_observations` 在计数 >0 时追加 `GuardResult(action="redact", rule="output.placeholder_contact", severity="medium", reason="已替换示例/占位联系方式（N 处）")`，不改变 `stop_reason`、不整答拒绝、reason 不含原文/号码。
4. 测试：
   - 新增 `backend/tests/harness/test_placeholder_contact.py`（22 项）：正例（`citation-020` 原句、括号/非括号、`示例号码`、全角数字、空格分组、`示例号码为`、`测试热线：12345`）、反例（`110/120/12356`、`0754-88888888`、`400-800-1234`、时间/日期/金额、普通示例文本、`测试：预算 10000 元`、全零日期/超长编号等）、多占位与幂等、保留 `[2]` 引用。
   - `test_ref_finalize.py` 增补 3 项、`test_fast_path_loop.py` 增补 2 项、`test_react_loop.py` 增补 2 项：覆盖 checker=None、语义校验看到净化文本、正常定稿替换、异常 fail-open 仍净化、SSE 最终正文与 citation 保留、guard 不含号码、原证据对象不变。
   - `backend/tests/business/test_bs_m4_06_ref_semantics.py` 新增 `test_bs_m4_06_placeholder_phone_sanitized_real_tei`：真实 PG+Qdrant+TEI，镜像 `citation-020` 的「心理咨询预约/预约方式」内容与回答，断言 prompt 无 `0000-0000000`、含固定话术，最终正文无占位号码且保留引用，`guard_events` 含 `output.placeholder_contact`（`redact/medium`、excerpt 含“1 处”且无 `0000`），净化后上下文与原证据块真实 TEI 余弦 > 0.70。

**验证证据**：

- 受影响 harness 单测：`tests/harness/test_placeholder_contact.py` 22 + `test_ref_finalize.py` 71 + `test_fast_path_loop.py` 34 + `test_react_loop.py` 61 = **188 passed**（本地 `.venv`，9.16s）。
- 真实栈业务场景：`tests/business/test_bs_m4_06_ref_semantics.py` **6 passed**（真实 PG+Qdrant+TEI；新增用例首跑曾出现一次 `RETRIEVAL_FAILED` 5100，单独重跑及全模块重跑均通过，按已知测试栈偶发检索失败记录）。
- 静态门禁：从 `backend` 目录 `ruff check app tests scripts` 通过；改动 4 个源文件 mypy 通过；`git diff --check` 通过。
- 未跑 195 全量重评；本点不宣称 A12/M4 达标；未改 `evals/fixtures/sample_kb.md`（种子卫生 TD-539）。

**合并与 CI（2026-12-17）**：PR #199（squash `dfa3097`）；PR CI backend `49879520567` pass 41m52s、secrets-and-deps `49879520581` pass 47s；main push CI backend `49888488700`/security `49888488630` 全绿；功能分支已删除。合并前因 `secrets-and-deps` 新披露 Vite critical 公告 GHSA-p4f5-76q4-ffq7 失败，先以独立 PR #200（squash `13ef390`）将 Vite 7.3.7→7.3.8（本地 `pnpm audit --audit-level high` exit 0、`pnpm build` 通过，PR CI frontend/e2e/secrets 与 main push frontend/security 全绿），再合并本 PR；审查记录见 `docs/review-log.md`（同上下文复核 0B/0M/3m 全部修复，未启用第二 review agent/上下文按流程记 Minor）。