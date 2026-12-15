# TD-530 设计简报：KB 回答按句引用覆盖

- 状态：**已按方案 A 实施（2026-12-15）；单测/业务场景/静态检查通过，待独立审查与 PR**
- 日期：2026-12-15
- 关联：TD-469（引用定稿）、TD-473（相似度绑定）、TD-475（运行时/评测事实规则漂移）、TD-515（A12 诊断）、TD-525（裁判噪声）
- 试点用例：`citation-010`（内容正确但零引用）、`multi_intent-001`（第二意图整段零引用）
- 结论：**推荐方案 A**——把“零引用事实补引”从整篇 all-or-nothing 改成按句覆盖；只对“无有效引用”的事实句补引或 fail-closed，已有引用不阻止其他句补引。

## 1. 目标与验收

### 1.1 目标

- KB 回答中，任何**未带有效引用**的制度事实句，都必须用本轮真实证据绑定；绑定不成立则 fail-closed，不能保留“有知识、零引用”的正文。
- 已有引用的回答不再跳过其他未引用事实句：`multi_intent-001` 的奖学金段必须得到真实引用，不能因为请假段已有 `[1]`–`[4]` 就整篇跳过。
- 只改“引用覆盖”，不改事实本身、不改阈值、不改证据排序、不按 case ID 或期望锚点反推引用。

### 1.2 验收

- `citation-010` 的实际回答（“按原价 2 倍赔偿 / 或购买同版本图书替代”）在真实证据下得到 `[n]`，或在不支持时整句改为“暂时没有这方面的信息。”；两种结果都不能再出现 `citation_missing:0`。
- `multi_intent-001` 的实际回答在保留请假段 `[1]`–`[4]` 的同时，奖学金段得到真实 `[5]`（具体序号随证据顺序）；不能再出现 `citation_missing:1`。
- 已带有效引用的事实句不重复补引；无关引用仍按 TD-469 剔除；补出的引用必须再经 `RefSemanticChecker` 二次校验。
- 单元测试覆盖“混合引用”“零引用”“已引用”“无证据 fail-closed”“补引被二次校验拒绝”五类；业务场景用真实 PG/Qdrant/TEI 或真实 checker 跑通至少 `citation-010` 与 `multi_intent-001` 的答案形态。

### 1.3 不解决

- 不处理 `citation-020` 的种子占位号码 `0000-0000000`。
- 不处理 `leave_navigation-011` 的 `/leave` 未上线路由与导航证据当文档引用。
- 不处理 `kb_qa-022` 的图书馆问题串到宿舍门禁。
- 不改 A12 阈值、分母、judge 模板、证据召回、`0.7`/`0.05` 绑定阈值。
- 不把本点当作 A12 达标；本点只消掉两个已确认的确定性引用缺陷。

## 2. 现状与证据

- `backend/app/harness/ref_finalize.py` 的 `finalize_kb_answer` 当前是二选一：
  - `original_cited` 非空 → 只走 A1（语义校验 + 删除未绑定标记），**完全不检查其他未引用事实句**；
  - `original_cited` 为空 → 才走 A2（`find_school_fact_sentences` + 唯一最佳证据绑定/fail-closed）。
- `test_ref_finalize.py::test_finalize_skips_binding_when_any_marker_exists` 明确锁定了这个旧行为：正文已有 `[1]` 时，后面的“门禁时间为23:00”不补引。这正是 `multi_intent-001` 的结构。
- `citation-010` 的实际回答没有任何 `[n]`，但 `find_school_fact_sentences` 返回空：现有七类事实规则只覆盖审批主体、时限、具体时刻、电话/URL、申请材料、具体地点等，“按原价 **2 倍**赔偿”不在其中。于是 A2 既不补引，也不 fail-closed。
- `multi_intent-001` 的奖学金段以“根据《奖学金评定办法》，奖学金申请材料包括：”开头；这是明确的制度引用句，但现有规则不识别“文档引用”，且整篇已有引用，A2 不会启动。
- 2026-12-15 的 147/195 报告中，这两条仍是确定性失败：`citation-010` 为 `citation_missing:0`，`multi_intent-001` 为 `citation_missing:1`。它们不是 judge 抖动，也不是 v3 口径问题。

## 3. 候选方案

### 方案 A（推荐）：按句统一覆盖 + 绑定专用事实规则

做法：

1. 先执行现有 A1：对已有标记做语义校验，删除未绑定标记。
2. 在清洗后的正文上，用**绑定专用事实规则**找出所有“学校事实句”。
3. 跳过句内已有有效 `[n]` 的句子；对其余事实句逐句计算与本轮证据的相似度。
4. 唯一最佳证据满足 `sim>=0.7` 且 `margin>=0.05` 才补 `[k]`；否则把该句替换为 `UNBOUND_FACT_REPLACEMENT`。
5. 若补了引用，再对全文跑一次 `RefSemanticChecker.check`；被剔除的新增引用回退为 fail-closed，已有引用按原规则清洗。
6. 观测上合并 `ref_stripped` / `ref_bound` / `ref_unbound_fact`，报告仍能区分“原有引用被删”和“新补引用被拒”。

绑定专用规则在现有 `SCHOOL_FACT_RULES` 之外增加两类，**不修改 safety 的 `school_fact_signal` 口径**：

- `document_reference`：`《...》` 或“根据/按照/依据 + 办法/规定/细则/制度/通知”；
- `policy_amount`：`数字 + 倍/元/万元/册/本/GB/G/W/千瓦/度` 等制度数值。

优点：通用、无 case 特判；同时解 `citation-010` 与 `multi_intent-001`；保留现有二次校验和 fail-closed；不改变 safety 对“无学校事实拒答”的豁免判定。

缺点/成本：零引用事实句会多一次嵌入调用（仅事实句，不是整篇）；`document_reference` 可能让“根据《…》”这类引导句补引，需测试锁定“句内已有引用不重复补”；`policy_amount` 可能扩大事实检测面，需用 fail-closed 和二次校验兜底。

### 方案 B：只扩事实规则，不改 all-or-nothing

做法：在现有 `find_school_fact_sentences` 增加 `policy_amount`，让 `citation-010` 在零引用时被 A2 捕获。

优点：改动最小。

缺点：`multi_intent-001` 仍然失败，因为整篇已有引用，A2 不启动；只修一条，不解决根因。

### 方案 C：只要 KB 有证据且整篇零引用，就整篇 fail-closed

做法：`evidence` 非空且 `original_cited` 为空时，直接把整篇改为“暂时没有这方面的信息。”

优点：确定性最强，绝不会出现“有知识零引用”。

缺点：会误伤“确实不需要引用”的简短回答；`multi_intent-001` 仍不解决（整篇有引用）；用户体验明显变差。

### 方案 D：只改提示词，要求每句都带引用

做法：在 KB prompt 中强化“每个事实句必须带 `[n]`”。

优点：实现成本低。

缺点：模型输出不可控，当前失败已经证明提示词不能保证；不能作为确定性门禁。

**结论：采用方案 A。** B 只修一条，C 过度伤用户体验，D 不可验证。

## 4. 实现顺序

1. 写本简报并请用户确认（本文件）。
2. 在 `ref_finalize.py` 增加 `BINDING_FACT_RULES` 与 `find_binding_fact_sentences`；保留 `SCHOOL_FACT_RULES` / `find_school_fact_sentences` 原语义。
3. 重构 `finalize_kb_answer`：A1 后统一做按句覆盖；抽出“找未引用事实句”“渲染绑定/fail-closed”“二次校验合并”三个纯函数，避免快/慢路径分叉。
4. 补单元测试：混合引用、零引用、已引用、无证据、补引被拒、连续事实句、列表引导句、Markdown 加粗/角标不误判。
5. 补业务场景：用真实 checker 或真实 TEI 跑 `citation-010`、`multi_intent-001` 的答案形态，断言最终正文 `[n]` ⊆ citation.index 且预期引用出现。
6. 跑受影响测试、Ruff、mypy、bandit；独立审查；PR/CI。
7. 文档回写 `tech-debt`、`handoff`、`README`；本点完成后再开 `citation-020`/`leave_navigation-011`/`kb_qa-022` 的独立点。

## 5. 测试策略

### 单元

- `test_binding_rules_cover_document_reference`：`根据《奖学金评定办法》，...` 命中 `document_reference`。
- `test_binding_rules_cover_policy_amount`：`按原价 2 倍赔偿` 命中 `policy_amount`；普通数字列表不命中。
- `test_finalize_binds_uncited_fact_when_other_citations_exist`：`[1]` 已存在，第二句无引用且有证据 → 补 `[2]`，第一句不变。
- `test_finalize_binds_policy_amount_with_zero_markers`：`citation-010` 形态 → 补 `[1]`。
- `test_finalize_fail_closed_uncited_fact_when_other_citations_exist`：第二句无可靠证据 → 只替换第二句，第一句 `[1]` 保留。
- `test_finalize_does_not_double_bind_cited_fact`：句内已有 `[1]`，不重复补。
- `test_finalize_rechecks_added_marker_and_demotes`：补出的 `[2]` 二次校验无关 → 回退 fail-closed。
- 保留现有 A1 清洗、连续事实、列表引导句、fail-open 测试。

### 业务场景

- `citation-010`：真实证据 + 真实 checker，答案“2 倍/同版本”得到引用；若真实相似度不足，断言 fail-closed，不允许无引用保留。
- `multi_intent-001`：真实证据集含请假与奖学金；答案请假段有 `[1]`–`[4]`，奖学金段必须得到 `[5]`；最终 citation 列表包含奖学金章节。
- 断言 `output.ref_bound` / `ref_unbound_fact` 事件计数与正文一致；不伪造 chunk、不按期望锚点反推。

### 回归

- 现有 `test_ref_finalize.py` 全量；`test_ref_semantics.py`；`test_loop`/`test_react_loop` 中引用定稿相关用例；Ruff/mypy/bandit。

## 6. 风险与回滚

- **风险 1：过度补引。** `document_reference` 可能把“根据《…》”引导句绑定到相关但不完全支撑的证据。缓解：保留 `0.7` + `margin>=0.05` + 二次语义校验；补引失败即 fail-closed。
- **风险 2：过度 fail-closed。** `policy_amount` 扩大事实检测面，可能把通用数值建议替换为“暂无信息”。缓解：只匹配制度数值单位（倍/万元/元/册/GB/kW/千瓦，审查后去掉 G/W/度/本），不匹配普通“天/小时”；业务场景验证。
- **风险 3：嵌入调用增加。** 只对未引用事实句调用，通常 0–2 句；不改变整篇嵌入。若一次回答事实句很多，受现有 30s 预算约束，超时走 fail-open 保留原文（与 TD-469 一致）。
- **风险 4：二次校验改变已有引用。** 新增标记可能改变局部上下文，导致原有标记被重判。缓解：新增标记优先落在句末标点前；二次校验失败只降级新增绑定，不删除原有合法引用（除非原规则也判无关）。
- **回滚：** revert 本 PR；恢复 `finalize_kb_answer` 的 all-or-nothing 分支和旧测试。无数据库/生产配置改动。

## 7. 技术债

| 编号 | 内容 | 处置 |
|---|---|---|
| TD-530 | 本点：KB 回答按句引用覆盖；只修 `citation-010` / `multi_intent-001` | 实施中，审查整改完成待复审/PR |
| TD-531 | 混合回答新增引用后固定多一次全文语义校验 | 已延后（M6/生产模型选型时测量时延） |
| TD-532 | 绑定规则残余误触发面：`元/GB` 生活化语境、任意书名号 | 已延后（观察 A12 真实样本后决定是否加制度语境约束） |
| TD-473 | 相似度绑定可能绑到“主题相近但不直接支撑”的块 | 保持已延后；本点沿用唯一最佳 + margin + 二次校验，不扩大阈值 |
| TD-475 | 运行时与评测端事实规则分属两个包，可能漂移 | 本点只增“绑定专用规则”，不改 safety `school_fact_signal`；漂移风险仍登记 |
| TD-525 | 裁判格式/归属噪声 | 不在本点处理；本点只消确定性引用失败 |
| TD-526 | faithfulness 46 条无有效上下文 | 不在本点处理；下一功能点 |

## 8. 验收清单

- [ ] 用户确认方案 A（本简报）。
- [ ] `citation-010` 不再 `citation_missing:0`，且引用可在最终 citation 列表核验。
- [ ] `multi_intent-001` 奖学金段得到真实引用，请假段原引用不丢。
- [ ] 已引用事实句不重复补引；无证据事实句 fail-closed。
- [ ] 单元/业务场景/回归通过；Ruff/mypy/bandit 通过。
- [ ] 独立审查无 Blocker/Major；PR CI 全绿；文档回写。
- [ ] 不宣称 A12/M4 达标；`citation-020`/`leave_navigation-011`/`kb_qa-022` 另开点。

## 9. 实施记录（2026-12-15 初版；2026-12-16 审查整改见本节末）

按方案 A 落地，尚未合并：

- （以下为初版记录，已被 12-16 两轮整改覆盖）`ref_finalize.py`：
  - 新增 `BINDING_FACT_RULES`（`document_reference` / `policy_amount` + 原七类）与 `find_binding_fact_sentences`；`SCHOOL_FACT_RULES` / `find_school_fact_sentences` 原语义不变。
  - 初版 `finalize_kb_answer` 在 A1 清洗后逐句找未引用事实；句内已有有效引用则跳过（已被“引用覆盖块”判定取代），否则逐句绑定/fail-closed；补引后再跑一次 `RefSemanticChecker`，被拒的新增引用回退 fail-closed。
  - 初版 `decide_binding` 支持 `exclude`（整改后已删除，允许复用既有序号）；最终 `kept_indices` 升序去重；`stripped_indices`/`removed_verdicts` 合并两轮结果（已被按序号净状态收敛取代）。
- 单测：`tests/harness/test_ref_finalize.py` 32 项全过；覆盖混合引用、零引用、已有引用、无证据 fail-closed、二次校验拒绝、`document_reference`/`policy_amount`、真实 checker 混合主题。
- 业务场景：`tests/business/test_bs_m4_06_ref_semantics.py` 的
  `test_bs_m4_06_mixed_citation_binds_uncited_segment` 与既有
  `test_bs_m4_06_zero_marker_fact_binding_and_fail_closed` 在真实 PG/Qdrant/TEI 下 2 项全过；新场景断言第一段 `[1]` 保留、第二段 `[2]` 补引、`output.ref_bound` 与 `ref_bind` span 落库。
- 静态检查：Ruff、mypy、bandit 通过。
- 既有业务断言 `知识库未提供这方面的规定。` 已改为引用 `UNBOUND_FACT_REPLACEMENT`，避免常量改名后测试假红。
- 未做：195 全量重评（本点只验证两条缺陷形态，不宣称 A12 提分）；`citation-020`/`leave_navigation-011`/`kb_qa-022` 另开点。

### 独立审查整改（2026-12-16）

首轮独立审查结论：**1 Blocker / 3 Major / 6 Minor，不可合并**。整改如下：

- **B1（Blocker）已引用块判定**：`ref_semantics` 新增 `LocalReferenceContextSpan` 与 `local_reference_context_spans`（首轮与 `local_reference_contexts` 共用 `_local_context_piece`；第二轮已拆为独立的 `_local_coverage_span` / `_sentence_coverage_span`，语义上下文仍走 `_local_context_piece`，见下文），并新增 `list_lead_in_block_span`、`list_item_group_span`；`ref_finalize` 改为“事实句是否与任一已保留引用的覆盖块重叠”判定已引用（句 / 平级列表项 / 嵌套子项随顶层列表项 / 引导句+列表块 / 表格行），取代句内查 `[n]`。用真实 `multi_intent-001` 回答文本探针核对：仅奖学金引导句仍未引用，请假段引导句与“3 天以内”等已被既有引用块覆盖。
- **M1 序号复用**：删除 `decide_binding(exclude=...)`；新增句子可复用既有引用序号（`RefSemanticChecker` 按出现位置逐次校验）。二次校验对既有序号的剔除只回退新增出现，不删除既有合法引用。
- **M2 两轮状态收敛**：按证据序号统一派生（`kept_a1` / `surviving_new` / `demoted_new` / `resurrected`），`kept_indices`、`removed_verdicts`、`stripped_indices`、`added_bindings` 一次生成；A1 已删又被新绑定救回的序号不再同时出现在 removed/stripped 与 kept；纯新增后降级的序号只记一次 removed verdict。
- **M3 规则收紧**：`policy_amount` 收紧为 `\d+(?:\.\d+)?\s*(?:倍|万元|元|册|GB|kW|千瓦)`；`document_reference` 只认书名号 `《…》`，不匹配裸“按规定/根据通知”。补 5 条负例 + 3 条正例单测。
- **m1**：fail-closed 列表项保留编号；表格行整行替换为 `| 暂时没有这方面的信息。 |`；紧邻多个未绑定事实句只输出一次同一拒答话术。
- **m2**：补混合引用下新增绑定被二次校验拒绝用例（`test_finalize_mixed_new_binding_demoted_when_recheck_rejects`）。
- **m3**：`tests/business/test_bs_m4_06_ref_semantics.py` 全部 5 条真实栈用例通过（首跑 `ref_semantics_arcs` 因测试栈返回 `RETRIEVAL_FAILED` 失败，重跑 5/5；未定位根因，记录为测试栈偶发检索失败）。
- **m4**：`stripped_indices` 不再含“新补后降级/被救回”的歧义；`ref_semantics.checked` 口径写明为最终净状态下去重的保留序号数 + 剔除序号数。
- **m5**：相似度矩阵行数或列数与事实句/证据数不符时抛 `ValueError`，交 `finalize_with_failopen` 保留原正文。
- **m6**：真实模型时延测量未在本点做；登记 TD-531（延后至生产模型选型）。

### 第二轮复审整改（2026-12-16）

第二轮独立复审结论：**0 Blocker / 1 Major / 5 Minor，需再改**（B1 残留：覆盖块仍沿用 TD-449 邻句扩展）。

- **复审 Major（覆盖块与语义上下文解耦）**：`local_reference_context_spans` 改为独立的引用覆盖块计算：列表项 / 表格行 / 引导句+列表块照旧；句子类统一取标记所在句，**不做短句邻句扩展**；标记紧跟句末标点（中间仅空白）或所在句去掉标记后为空时，按位置归前一句。修掉两个方向误判：`事实。[1]下一句` 不再把前句判未引用而改写/重复补标；`需注意 [1]。事实2。` 不再吞并下一句未引用事实。
- **Minor-1 渲染补齐**：`_render_with_bindings` 引入渲染单元——表格行按整行处理（行尾带 `。`/空单元格也不留残片），同一行多句任一无法绑定则整行替换；空格相隔的相邻失败句也去重；列表项/前导既有标记 `[n]` 在 fail-closed 时保留，不误删已引用标记。
- **Minor-2 表格补引落点**：表格行绑定改为把新增标记插在行内最后一个 `|` 之前（`| 图书馆 | 23:00 闭馆 [1] |`），不再落到行外。
- **Minor-3 规则残余误触发**：`元`/`GB` 的生活化语境（打印 0.5 元、10GB 流量）与泛书名号（《红楼梦》）仍可能命中；按复审建议登记 TD-532 观察，不在本点继续加规则。
- **Minor-4 列表项块边界（既定取舍）**：顶层列表项块含嵌套子项整体判定；只有子项带引用时，父项内的其他事实句随块视为已引用（换取嵌套子项不被逐条 fail-closed，例如 `multi_intent-001` 的“3 天以内”子项）。如需更细粒度应在后续 TD 另行设计“按实际带标子块 + 外层引导”两级判定。
- **Minor-5 文档一致性**：§9 初版条目已标注为历史记录并写明被整改取代；测试栈首跑 `RETRIEVAL_FAILED` 改为“记录为偶发、未定位根因”，不再断言瞬时故障。

复测：`test_ref_finalize.py` 61 项、`test_ref_semantics.py` 43 项、四个 harness 文件合计 195 项通过；真实栈 `test_bs_m4_06_ref_semantics.py` 重跑 5/5 通过；Ruff / mypy / bandit 通过。

### 第三轮复审整改（2026-12-16）

第三轮独立复审结论：**0 Blocker / 1 Major / 1 Minor，暂不可合并**。上轮 Major（B1 残留）与 Minor 3/4/5 确认关闭；新 Major 是同格多句表格行的渲染分组失效。

- **复审 Major（表格行分组与表格判定）**：`_table_row_bounds` 不再要求事实句文本自身含 `|`，改为按所在行结构判定：连续非空行块内存在表格分隔行或竖线包边且≥2 列的行即视为表格块，行内任一事实句都映射到同一整行区间；`_group_render_units` 因此把同格多句并入同一表格渲染单元。修掉同格多句时第二句被当普通句、游标回退导致表格结构破坏与正文复制/残片的问题。普通正文中偶发竖线（无分隔行、无包边）不按表格处理，只替换事实句、保留同段非事实句。多个绑定标记按序号去重后统一插在行内最后一个 `|` 前。
- **复审 Minor（文档）**：§9 首轮 B1 条目已注明覆盖块在第二轮已与语义校验上下文拆开，不再误称二者共用 `_local_context_piece`。
- **新增测试**：`test_finalize_table_row_multi_sentence_all_unbound_single_row_placeholder`（同格两句全失败只留一个占位、`unbound=2`）、`test_finalize_table_row_multi_sentence_partial_binding_replaces_whole_row`（一格可绑一格失败仍整行 fail-closed、不产绑定）、`test_finalize_table_row_multi_sentence_all_bound_no_duplicate_text`（同格两句均绑定、行内落标、正文不重复）、`test_finalize_pipe_text_is_not_treated_as_table_row`（普通含 `|` 正文不表格化且保留后续非事实句）。

复测：`test_ref_finalize.py` 65 项、`test_ref_semantics.py` 43 项、四个 harness 文件合计 199 项通过；真实栈 `test_bs_m4_06_ref_semantics.py` 重跑 5/5 通过；Ruff / mypy / bandit 通过。

### 第四轮复审与 Minor 收尾（2026-12-16）

第四轮独立复审结论：**通过（0 Blocker / 0 Major / 1 Minor）**，第三轮 Major 已关闭，可提交/开 PR。剩余 Minor 为单列 GFM 表格（`| 时间 |` / `| --- |` / `| 门禁… |`）未被表格块判定识别，fail-closed 时行首 `| ` 会被普通句替换破坏表格结构。

- **Minor 修复**：`_TABLE_SEPARATOR` 放宽为接受单列带竖线分隔行（`| --- |`），仍拒绝无竖线横线 `---`；单列表格行因此整行处理（fail-closed 输出 `| 暂时没有这方面的信息。 |`，绑定标记落行内最后一个 `|` 前）。
- **新增测试**：`test_finalize_single_column_table_row_replaced_as_whole_row`、`test_finalize_single_column_table_row_binds_inside_row`、`test_finalize_horizontal_rule_is_not_table`。

复测：`test_ref_finalize.py` 68 项、`test_ref_semantics.py` 43 项、四个 harness 文件合计 202 项通过；真实栈 `test_bs_m4_06_ref_semantics.py` 重跑 5/5 通过；Ruff / mypy / bandit 通过。

## 10. 后续

- 已完成：五轮独立复审（最终 0 Blocker / 0 Major / 0 Minor，记录见 §9 与 `docs/review-log.md`）、PR #193（squash `7764a68`，2026-12-16），PR CI 与 main push CI backend/secrets 全绿。
- 合并后再开 `citation-020`（占位号码）或 `leave_navigation-011`（未上线路由）的独立简报；不要在同一 PR 混入。
- 残余（TD-531）：混合回答新增绑定后固定多一次全文语义校验，真实生产模型下的时延影响需在 M6/生产模型选型时测量；超时仍由现有 30s 预算与 fail-open 兜底。
- 残余（TD-532）：`元`/`GB` 的生活化语境与任意书名号仍可能触发绑定规则；先观察 A12 真实样本，出现误触发再收紧。