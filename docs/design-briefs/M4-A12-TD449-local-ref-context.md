# M4-A12 TD-449 — 引用语义按局部上下文校验实现前设计简报

> 对应规则：`AGENTS.md` §1/§5/§6/§10/§11。状态：**已合并（PR #129 → squash `2a4ce20`）；第二轮 0B/1M 已修复，第三轮 0B/0M PASS；refusal 20 条严格 5 轮复评仍 12/20=60%，不宣称 A12 达标或 M4 退出**。
> 背景：TD-446 合入后 refusal 20 条严格 5 轮复评仍为 12/20=60%。001/006/010/020 的正文 `[n]` 与最终 `citation.index` 不一致，其中部分合法局部引用被整段答案语义校验误删。

## 1. 目标与验收

### 1.1 目标

把引用语义相关性比较从“整段答案 vs 每个被引 chunk”改为“每个 `[n]` 出现位置的局部上下文 vs 对应 chunk”，修掉多主题答案中局部合法引用被整段向量稀释而误删的问题。

本点只修正语义校验的比较范围与判定聚合方式，保持现有输出协议：

- `[n]` 仍在正文流式阶段原样发出；
- 语义校验仍在流结束后、`citation` 事件发出前执行；
- 被剔除的引用仍不追加已流入正文本地撤回；
- `output.ref_irrelevant` guard 与 `ref_semantics` verify span 继续留痕；
- TD-446 的 `output.ref_consistency` 与评分端确定性门禁继续作为最终一致性防线。

### 1.2 依据

- `docs/spec.md` AI-04：引用 chunk_id 必须真实存在、属于当前租户/版本、与答案相关。
- `docs/design.md` §6.5、§7.5：citation 前嵌入余弦校验，阈值 `kb_ref_min_similarity=0.7`；失效引用剔除并留痕；`nav:` 证据豁免。
- `docs/tech-debt.md` TD-449：现状使用整段答案嵌入，多主题回答中逐条合法引用被误删。
- 现有代码 `backend/app/harness/ref_semantics.py`：`RefSemanticChecker.check(answer_text, evidence)` 只生成一个整答案向量；快路径与 ReAct 共用该 checker。

### 1.3 验收编号

- **TD449-A1**：每个正文 `[n]` 都作为一个独立出现位置检查；同一序号重复出现时，不得由其中一处相关自动掩盖另一处无关。
- **TD449-A2**：多个不同序号位于同一局部上下文时，共享一次上下文嵌入，但分别与各自证据比较。
- **TD449-A3**：局部上下文优先取标记所在句；句子过短、仅剩引用尾注、无标点或边界无法可靠识别时，按下文确定性规则在同一段落内扩展或有界截取，不跨空行段落。
- **TD449-A4**：Markdown 列表项、表格行/表头、换行、全角/半角引用标记、全角数字和括号内空白均稳定处理；纯关键词白名单不得作为相关性判据。
- **TD449-A5**：继续使用 `cosine_similarity >= min_similarity`；生产阈值仍为 `0.7`。不得降低阈值、关闭语义校验或以本地上下文为理由放宽判据。
- **TD449-A6**：`nav:` 证据继续直接判相关（sim=1.0），不进入嵌入；零引用不触发嵌入。
- **TD449-A7**：checker 签名保持 `check(answer_text, evidence)`，异常仍由两条 loop 的既有 fail-open 逻辑处理；不得把校验故障静默当成相关或无关。
- **TD449-A8**：证据级 verdict 以“所有出现位置均相关”为保留条件，`similarity` 记录各出现位置中的最小值；被剔除的守卫原因明确写“局部上下文”。
- **TD449-A9**：guard/span 仅记录数量、序号、局部模式、字符位置和相似度；不得记录答案上下文正文、证据正文、PII 或提示词。
- **TD449-A10**：快路径与 ReAct 的 SSE citation 集合、guard_events、trace span 和数据库副作用一致；补真实 TEI 业务链。本点不宣称 A12 达标，也不据此退出 M4。

## 2. 现状与证据

当前实现：

```text
texts = [answer_text, evidence[i].text, ...]
answer_vec = vector(answer_text)
similarity = cosine(answer_vec, evidence_vec)
```

问题示例：

| refusal | 正文结构 | 现行整段比较 | 期望 |
|---|---|---|---|
| 003 | 多个不同主题句各带引用 | 整段主题向量被稀释，`[1]`/`[3]` 被删 | 各句只与直接支撑该句的证据比较 |
| 010 | 考试规则问题分多句作答 | 整段答案与单条短 chunk 相似度不足 | 保留支撑对应句的 `[1]`/`[2]` |
| 020 | 总结多个制度条目 | 多主题整段向量稀释局部引用 | 保留每条被局部句子支撑的引用 |

TD-446 已证明这不是不可见质量问题：误删产生后，后端会写 `output.ref_consistency`，评分端也会以 `citation_marker_unbound:n` 确定性失败。根因仍是 TD-449 所指的局部上下文丢失。

现有真实 TEI 探针给出阈值依据：相关答案/chunk 对约 0.82–0.85，无关对约 0.56–0.68，`0.7` 是当前可实现的分界。TD-449 只改变被比较的答案上下文，不改变这一门限。

## 3. 约束与非目标

1. 不修改回答正文、citation 编号或 SSE 事件顺序。
2. 不新增数据库迁移、前端行为或公开 API。
3. 不新增模型调用；只增加一次嵌入端口调用中的文本项数量。
4. 不改变 12k token 预算、30s 回合上限、检索次数或引用条数上限。
5. 不以关键词、固定话术或“本句含学校名词”绕过余弦判断。
6. 不为通过评估而删除合法引用，也不为保留引用而扩大证据 cohort。
7. 本点解决“局部相关性被整段向量稀释”；无法替代 TD-446 的一致性门禁。

## 4. 候选方案

### 方案 A：每个标记只使用所在句

做法：以句号、问号、感叹号、分号或换行为边界，截取标记所在句，与对应 chunk 比较。

优点：

- 上下文最窄，最容易避免多主题稀释；
- 嵌入输入短，延迟低；
- 边界规则简单，便于确定性测试。

缺点：

- “详见 [1]”“如上所述 [1]”等句过短，缺少前句语义；
- 列表续行、表格数据行、无标点长段落容易丢失解释上下文；
- 英文缩写、Markdown 表格中的标点可能造成错误切分；
- 单独采用时误杀可能从多主题问题转为指代/结构问题。

### 方案 B：每个标记使用所在段落

做法：以空行分隔段落，整段与对应 chunk 比较。

优点：

- 对指代、列表和表格上下文更稳定；
- 比整篇答案窄，仍能明显减少跨主题稀释。

缺点：

- 一个段落包含多个主题时仍会稀释合法引用；
- 同一证据在段落内某处无依据、另一处有依据时，无法定位具体污染位置；
- 长段落会复制当前整段问题，只是范围变小。

### 方案 C（推荐）：句子优先、结构化上下文兜底的有界混合方案

做法：

- 先定位每个标记出现位置；
- 普通正文取所在句；
- 句子过短、仅剩引用尾注或标记处于边界时，纳入同段相邻句；
- Markdown 列表项取完整列表项，表格取当前行并附带该表的表头；
- 无可靠句边界时取同段全文；
- 任何上下文超过上限时，以标记位置为中心有界截取。

优点：

- 保留句级局部的低稀释，同时覆盖指代、列表、表格和无标点文本；
- 规则仍可确定、可单测，不新增模型调用；
- 每个标记独立判定，直接消除重复引用互相掩盖；
- 不需要修改快路径/ReAct 的 checker 调用签名。

缺点：

- 比纯句子多一层边界启发式；
- 需要固定上下文最大长度并测试 TEI 延迟；
- 跨段指代仍无法完整理解，作为技术债明确跟踪。

选择原因：方案 A 的简单边界在真实回答的列表/表格/指代中容易形成新的误删；方案 B 保留当前多主题稀释根因。方案 C 用确定性的逐级兜底取得覆盖与延迟平衡。

### 方案 D（不采用）：额外 LLM/交叉编码器逐引用判断

做法：让独立的 claim-to-evidence 模型判断每个句子的引用是否被证据支持。

优点：语义能力最强，可处理否定、指代和复杂推理。

缺点：

- 每回合增加一次或多次模型调用，首答案延迟与 30s 预算压力大；
- 输出带随机性，会引入新一轮 judge/guard 校准问题；
- 新增成本、超时、熔断与可用性路径，超出 TD-449 的最小修复范围。

结论：本轮不做。若方案 C 在真实评估中仍有系统性局限，另开 TD-450 以 reranker/claim verifier 做探针和选型，不提前接入聊天主链。

## 5. 方案 C 的确定规则

### 5.1 标记出现位置

新增纯函数，沿用 `REF_MARKER` 与 `ref_marker_index`：

```text
parse_reference_occurrences(answer_text, evidence_count)
    -> [{index, start, end}, ...]
```

- 保留每次出现，不先去重；
- `parse_cited` 继续从出现位置派生唯一、升序序号，兼容现有调用；
- 超界、畸形和不成对括号仍由既有统一口径处理；
- 全角/半角方括号、全角数字和括号内空白继续支持。

### 5.2 上下文边界优先级

对每个出现位置按以下顺序生成一个上下文：

1. **Markdown 列表项**：标记位于列表项行时，取该项及其续行，直到下一个列表项或空行。
2. **Markdown 表格行**：标记位于连续表格行时，取该表的表头行（若存在）和当前数据行；不在同一表内的其他行不纳入。
3. **普通正文句**：以 `。！？!?；;` 或物理换行作为句边界，取标记所在句。
4. **同段扩展**：去掉所有引用标记和首尾空白后，若语义字符少于 4 个（按 Unicode alphanumeric 计数，不依赖具体语言或关键词），在同一空行段落内纳入相邻句；最多向两侧各扩展一句。
5. **无可靠句边界**：取所在空行段落。
6. **长度上限**：局部上下文最多 600 个 Unicode 码点。超长时以标记位置为中心，尽量在标点/空白处截取前后各有界窗口；同一超长段内的不同标记各自生成上下文。

边界解释：

- 物理换行在普通正文中也作为边界，避免无句号的多行答案把多个主题合在一起；
- 空行是段落硬边界，除表格表头/当前行配对和列表续行外不得跨过；
- 标点集合不包含逗号，避免把完整修饰结构切碎；
- 每个上下文移除引用标记后再嵌入，避免编号本身影响语义；
- 空白规范化只用于生成嵌入输入，不改写原答案。

### 5.3 嵌入与判定

1. 过滤超界标记后，`nav:` 证据直接得到 `similarity=1.0, relevant=true`，不进入上下文或证据嵌入。
2. 对每个非 `nav:` 标记出现位置生成局部上下文；相同规范化上下文文本只嵌入一次，并缓存向量。
3. 每个被引 chunk 文本只嵌入一次，复用给该序号的全部出现位置。
4. 将去重后的上下文和去重后的证据放进一次 `EmbedPort.embed(...)` 调用；TEI 适配器内部仍按既有批量上限切分。
5. 每次出现独立计算余弦：`occurrence_relevant = similarity >= min_similarity`。
6. 同一序号聚合为：
   - `verdict.similarity = min(各出现位置 similarity)`；
   - `verdict.relevant = all(各出现位置 occurrence_relevant)`；
   - `verdict.occurrence_count = 出现次数`；
   - `verdict.irrelevant_occurrence_count = 未命中值数量`。
7. citation 只保留 `verdict.relevant=true` 的序号。重复引用中任一处无关即剔除该证据，避免“一处相关覆盖另一处无关”。
8. 判定恰等于阈值仍算相关，保持 `>=` 边界。

### 5.4 故障与降级

- checker 的嵌入异常仍原样抛出，由快路径/ReAct 现有 `except` 记录 warning 并按正文引用 fail-open；
- 局部上下文提取是纯字符串操作，不吞异常；若实现缺陷导致异常，也走同一 fail-open，避免聊天硬失败；
- 空白答案没有标记时直接返回空结果，不调用嵌入；
- 只有引用标记、没有实质上下文时，规范化上下文为空串；按 `similarity=0.0` 保守剔除该 citation。空串不进入嵌入批次，也不得用固定常量冒充相关证据；
- checker 返回值结构异常（例如 verdict/occurrence 字段缺失或计数不一致）在调用方统一 fail-open，按正文可解析引用保留 citation，避免观测代码中断已开始流式的回合。

### 5.5 可观测性

保持现有规则码和事件层级，只修正口径：

- `output.ref_irrelevant` 的 reason 改为“引用 [n] 的局部上下文与证据语义相关性不足（sim=...）——citation 剔除”；
- `ref_semantics` span 的 `attributes` 增加去敏数值字段：
  - `checked`: verdict 数；
  - `removed`: 被剔序号数；
  - `min_similarity`: 阈值；
  - `non_nav_occurrence_count`: 非 nav 引用出现位置总数；
  - `removed_indices`: 逗号分隔序号；
  - `removed_context_modes`: 逗号分隔的 `sentence/neighbor_sentence/list_item/table/paragraph/bounded` 等模式；
  - `irrelevant_occurrence_positions`: 只记录脱敏后的字符位置或出现次序，不记录正文。
- 不记录上下文文本、chunk 文本、问题正文、用户身份或 PII。
- `output.ref_consistency` 仍按 TD-446 在语义结果之后比较正文标记与最终 citation.index。

## 6. 接口与文件影响

预计修改：

| 文件 | 变更 |
|---|---|
| `backend/app/harness/ref_semantics.py` | 标记出现位置、局部上下文生成、批量映射、逐出现位置判定、去敏元数据 |
| `backend/app/harness/loop.py` | 修正 guard/trace 口径与局部上下文统计；调用签名不变 |
| `backend/app/harness/react_loop.py` | 与快路径同口径 |
| `backend/tests/harness/test_ref_semantics.py` | 提取规则、重复引用、同句多标记、列表/表格/长句、阈值与 nav 单测 |
| `backend/tests/harness/test_fast_path_loop.py` | SSE、guard、span、异常 fail-open 弧 |
| `backend/tests/harness/test_react_loop.py` | 与快路径同弧 |
| `backend/tests/business/test_bs_m4_06_ref_semantics.py` | 真实 TEI 多主题保留、局部幻觉剔除、全失效、数据库副作用 |
| `docs/design.md`、`docs/test-plan.md`、`docs/tech-debt.md` | 实现后同步落地口径、测试证据和 TD 状态 |
| `docs/handoff.md`、`README.md` | 功能点完成后更新当前状态 |

不修改：数据库 schema、迁移、API schema、SSE 字段、前端、提示词版本。提示词已经要求“只引用直接支撑该句的证据”，本点用校验器兑现该约束。

## 7. 实现顺序（TDD 红 → 绿 → 重构）

1. **纯函数红测**：标记出现位置、句/段落/列表/表格提取、短句扩展、600 码点截取、全角标记。
2. 实现 `parse_reference_occurrences` 与局部上下文提取；保持 `parse_cited` 输出不变。
3. **checker 红测**：多主题全保留、局部无关剔除、重复引用一处无关即整体剔除、同句多标记共享嵌入、零引用与 nav 豁免。
4. 实现去重批量嵌入和 verdict 聚合；阈值测试继续锁 0.7 边界。
5. **loop 红测**：快路径与 ReAct 的 citation 集合、`output.ref_irrelevant`、`output.ref_consistency`、span 属性与 fail-open。
6. 修正两条 loop 的 reason/trace 口径，不改 SSE 时序。
7. **真实业务红→绿**：真实 PG/Redis/MinIO/Qdrant/TEI 跑 BS-M4-06 新旧弧，并补多主题与重复引用弧。
8. 跑受影响子集与静态门禁，执行独立审查；修复后重跑受影响用例与业务场景。PR CI 全绿后才进入合并授权。

## 8. 测试策略

### 8.1 单元

| 场景 | 预期 |
|---|---|
| 两主题答案，整段混合向量与各证据正交，但各句局部向量相关 | 两条 citation 全保留 |
| 一句相关、一句明确无关 | 无关序号剔除 |
| 同一证据在相关句与无关句各出现一次 | 整体剔除，不能由相关出现位置抵消 |
| 同一句含 `[1][2]`，两个证据各自相关 | 只嵌入一次上下文，两个 verdict 均保留 |
| 短句“详见 [1]” | 纳入同段前句/后句后判定 |
| 无标点长段落 | 有界窗口生成，不崩溃、不跨段 |
| Markdown 列表续行 | 整个列表项作为上下文 |
| Markdown 表格行 | 表头+当前行，不混入其他表格 |
| 全角、半角、空白、重复标记 | 出现位置精确，原解析集合不变 |
| `nav:` 和普通证据混合 | nav 直接相关，普通证据仍校验 |
| 无引用 / 异常 / 阈值等于 1.0 | 分别不嵌入、抛给调用方 fail-open、`>=` 判相关 |

### 8.2 集成与业务

- 快路径：多主题引用全保留；局部幻觉被剔除；正文与 citation 差集写 `output.ref_consistency`。
- ReAct：与快路径相同 SSE/citation 集合、相同 guard_events 与 span。
- 真实 TEI BS-M4-06：
  - Given 多主题答案每个句子引用各自证据，When 回合结束，Then 全部 citation 发出、无 `ref_irrelevant`、无 `ref_consistency`；
  - Given 一句正确、一句为幻觉引用，When 校验，Then 仅保留正确序号，数据库有对应 guard/span；
  - Given 同一 chunk 在相关与无关句重复引用，Then 该序号整体剔除；
  - Given 全部局部上下文无关，Then citation 为空且正文不变。
- 两条 loop 的 FakeChecker 测试继续证明调用层 fail-open 与事件顺序；真实 checker 单测证明判据。

### 8.3 评估与性能

- refusal 20 条严格 5 轮复评必须保留 20 条分母和 95% 门槛，报告继续标为诊断；不能把本点单次结果当 A12 达标。
- 观察 001/006/010/020 的正文标记与 citation.index 是否收敛；仍失败时按确定性失败码归因，不用 judge 翻案。
- 性能：普通答案仍为一次嵌入端口调用；输入由 1 个长整段改为少量短局部上下文 + 去重证据。记录嵌入端点调用次数、总时延和上下文模式分布。不得影响 P95 首字指标（校验发生在首字后）。

## 9. 预判技术债

- **TD-450（已登记，已采纳；目标 `M4-A12-REF-QUALITY`）**：确定性句子/段落边界无法理解跨段远指代、复杂否定、多跳推理，同 chunk 的多个事实也会稀释局部句与整 chunk 的相似度。真实 refusal-020 已触发复查条件；后续先处理 TD-445，再以离线 reranker 或独立 claim-evidence verifier 对比校准，方案须另写简报并经用户确认。验收沿用 20 条严格 5 轮与 refusal 95% 门槛；进入主链前不改阈值。
- **TD-451（已登记，已延后）**：表格/列表依赖 Markdown 结构信号，非标准表格、嵌套列表仍可能退化到段落窗口。当前 refusal-020 的 trace 为 `sentence,list_item`，未触发该缺陷；在 TD-450 修复后的下一次复评或专门结构样本仍复现时再写简报并扩展解析。
- **TD-452（已完成）**：TD-449 合入后的真实 refusal-010 为模型改写回答，正文 `[1][2]` 与实际 citation `[1][2]` 一致且分别由局部事实支撑，已取得有效引用全保留证据；该用例仍因要点覆盖/judge 不稳定未通过，不影响本项独立验收。

## 10. 回滚与风险

- 无需数据迁移；回滚只需 revert 本功能点代码与文档。
- 若局部上下文实现导致真实 TEI 下误删增加，恢复旧 checker 的整段答案比较；TD-446 一致性门禁始终保留。
- 若可观测字段出现正文/PII，按安全红线视为 Blocker，阻断合并并修复。
- 不新增 feature flag 关闭语义校验；不可用故障只走既有 fail-open，质量判据不可在配置中绕过。

## 11. 高风险确认与完成条件

本点涉及 **AI 引用护栏、评分可信度与用户可见 citation 副作用**，按 `AGENTS.md` §11.7 属高风险功能。需要用户确认本简报的 **方案 C**、600 码点上限、重复引用“任一处无关即整体剔除”、`0.7` 阈值保持不变、无新增模型调用。确认后才能写生产代码。

完成条件：

1. TD449-A1–A10 全部实现并有对应测试。
2. 受影响单测、两条 loop 集成、真实 TEI BS-M4-06、ruff/mypy/bandit/alembic check 通过。
3. 独立审查无 Blocker/Major；修复后复跑受影响测试与业务链。
4. PR CI 全绿；经用户单独授权后才可 squash/rebase 合并。
5. 合入后跑 refusal 20 条严格 5 轮诊断复评，更新 handoff/README；在达到 95% 且全部门禁通过前，不宣称 A12 达标或 M4 退出。

## 12. 实现结果与门禁证据（2026-12-02）

- 已实现 `parse_reference_occurrences`、`local_reference_contexts` 与逐出现位置 verdict；普通句、相邻句、列表项、表格行+表头、段落和 600 码点有界窗口均去除引用标记后进入语义比较。
- 同一规范化上下文只嵌入一次，证据文本按出现序号去重；一次 `EmbedPort.embed(...)` 批量调用完成全部比较。`nav:` 不进入嵌入。同一序号聚合为所有出现位置均相关才保留，相似度取最小值。
- 两条 loop 的 citation 集合、`output.ref_irrelevant`、`output.ref_consistency` 与 verify span 落库一致；新增 span 字段只记录 `non_nav_occurrence_count`、序号、模式、位置和阈值，不记录答案上下文或证据正文。
- 真实 TEI 业务回归：多主题合法引用 `[1]`/`[2]` 实测相似度为 `0.866718`/`0.864209`；局部幻觉、全失效和同一 chunk 一处相关一处无关均按预期剔除，正文保留且 guard/span 副作用正确。
- 首轮独立审查为 **0 Blocker / 0 Major / 4 Minor**。已修复：GFM 表格省略首尾管道时仍识别表头；checker 异常返回结构纳入两条 loop 的统一 fail-open；纯标记空上下文明确为保守剔除；600 码点窗口按标记起止位置保留两侧至少 16 个码点。
- 第二轮聚焦复审为 **0 Blocker / 1 Major / 4 Minor，CHANGES_REQUIRED**。Major：仅凭正文含 `|` 会把普通多行管道正文误判为 GFM 表格并丢弃中间行。已改为必须存在真实 GFM 分隔行；同时补齐 checker 数值、布尔、数量、索引和模式结构校验，补右侧窗口与异常返回值覆盖，将 span 字段改为 `non_nav_occurrence_count`，并新增 ReAct 真实 guard/span 业务弧、改为按本轮真实证据编号生成脚本以消除检索顺序依赖。
- 第三轮独立聚焦复审为 **0 Blocker / 0 Major / 4 Minor，PASS**。独立复跑 ruff、mypy（348 files）、三个 harness 文件 104 passed 与 diff check；BS-M4-06 收集 2 例，与主流程 106 合计口径一致。审查确认 GFM 必须真实分隔行、普通管道正文回退句级、malformed checker 统一 fail-open、重复序号聚合和 FastPath/ReAct 副作用一致。
- 第三轮 Minor 处置：严格整数校验与 CR-only 行尾边界已修复并补测；非标准表格/嵌套列表退化登记 TD-451，真实改写覆盖登记 TD-452；同 chunk 多事实稀释归 TD-450。
- 修复后最终合并门禁：3 个受影响 harness 文件 + 真实 PG/Qdrant/TEI BS-M4-06 **107 passed / 49.91s**；`ruff check app tests scripts alembic`、`mypy --no-incremental app tests`（348 files）、bandit（app/alembic）、`alembic check` 与 `git diff --check` 通过。
- 已获用户授权并随 PR #129 squash 合并为 `2a4ce20`；PR backend `46885204637` 通过（34m59s，2023 passed / 41 skipped），security `46885204572` 通过；main push backend `46904573986` 通过（38m10s，2023 passed / 41 skipped，TOTAL 90%，关键包 79.92/82.41/81.25/66.67%），security `46904574014` 通过。
- 合并后用重建的真实 PG/Redis/Qdrant/TEI 栈完成 refusal 20 条 `strict-repeat-v1` 严格 5 轮复评，仍为 **12/20=60%**（collected SHA-256 `795e97da…`、report SHA-256 `eaa5182a…`，`diagnostic_only=true`）。
- 001/006 转通过，003/005 转失败；010 的 `[1][2]` 与 citation 已一致，真实改写引用全保留，完成 TD-452 至少一条验收证据；020 仍用 `ref_semantics` 剔除 `[1]`–`[4]`，证明复杂多主题 claim-evidence 误差未收口，后续归 TD-450；本样本未证明 TD-451 的结构边界缺陷。TD-449 实现交付不构成 A12 达标或 M4 退出，完整证据见 `docs/evals/M4-A12-refusal-2026-12-02-TD449.md`。
