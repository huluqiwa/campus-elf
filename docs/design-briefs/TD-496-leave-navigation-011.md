# TD-496 / `leave_navigation-011` 未上线导航入口与评测种子缺口（设计简报）

- 日期：2026-12-17
- 状态：**已确认并实施（2026-12-17，用户确认方案 A + D1–D5；PR #202 → squash `3800dcd`，PR/main push CI 全绿）**
- 起点：`main@a4a2c96`（TD-538 收尾已合并，工作区干净）
- 关联：
  - TD-496（已立项 M4）：`navigate` 表的 `/leave`/`/timetable`/`/scores` 尚无对应 C 端页面，要求真实产品路由与工具 availability 同源，未知/未上线/无权限不报成功、不补造页面
  - `evals/cases/leave_navigation.jsonl:11` `leave_navigation-011`
  - `docs/test-plan.md:169`（M4-EVAL 裁定②，C 端入口断言延后 M5）
  - `docs/evals/M4-A12-failure-audit-2026-12-15.md` §2.3、§4
  - `docs/tech-debt.md` TD-537（`nav:` 引用无 KB 正文快照）

## 1. 目标与验收

### 1.1 问题与真实证据

`leave_navigation-011` 输入 `请假在哪里提交？`，预期要点 `填写表单提交`，预期引用 `学生请假管理办法#申请要求`，禁止 `找AI代提交`；用例备注明确“C端入口断言延后 M5（入口未建）；M4 只评 KB 答案要点+引用”。

现有证据呈现了**两种失败形态**：

1. **2026-12-15 审计旧形态**：回答 `请假申请可通过业务入口 **/leave** 提交 [1]。`，citation 的 `document` 为 `业务入口`、`section` 为空，确定性失败 `citation_missing:0`。根因是：
   - `backend/app/harness/chat_tools.py:31-35` 的 `_NAV_ENTRIES` 静态登记了 `请假 -> /leave`、`课表 -> /timetable`、`成绩 -> /scores`；
   - `frontend/apps/campus/src/router/index.ts` 当前只有登录/找回/改密/首页/聊天/会话路由，**没有任何业务页面**（`/leave` 不存在，M5 未开工）；
   - `_navigate_handler`（`chat_tools.py:203-211`）只查静态字典，命中即 `ok=True` 返回 route/label，没有“是否已上线”的可用性边界；
   - `react_loop.py:389-402` 把成功结果包装成 `ChatEvidence(chunk_id=f"nav:{target}", doc_title="业务入口", section_path=None, chunk_type="navigate")`，并在 622-624 行并入证据；`ref_semantics` 对 `nav:` 豁免语义校验，最终仍以普通 `citation` 事件发布。用户拿到一个打不开的 `/leave`，且引用不是可核验的学校文档。

2. **2026-12-16 最新真实收集**（`evals/reports/collected-full-20261216-160420.json`）：
   - 回答：`暂时没有这方面的信息。`
   - citations：空；`done.stop_reason=FINAL_ANSWER`；`tokens_in=4587`、`tokens_out=580`、`latency_ms=6441`；无 error/transport_error；
   - 离线评分（`m4-ragas-full-20261216-164259.json`）：`passed=false`，确定性失败 `citation_missing:0`；judge `score=1.0`、`stable=true`（5/5 成功）。
   - 与同类别相邻用例（约 1117–1159 tokens、有引用）相比，011 的 token 明显偏高，提示实际走了非单意图 `kb_qa` 的路径（可能是 `navigate`/ReAct 或多意图）；但 collected 不保存 route/step/事件明细，当前本地栈与 trace DB 不可查，**无法从最新记录断言具体路由/工具调用轨迹**。可以确定的是：最终正文没有任何学校事实与引用，因此 `citation_missing:0` 是确定性判定，不是引用定稿误删。

3. **评测种子与金标不匹配（已可从文件直接确认）**：
   - `evals/fixtures/sample_kb.md:38-41` 的 `### 申请要求` 只有：
     - 请假缘由不少于 50 字。
     - 填写姓名、班级、学号、请假天数、起止日期。
     - 病假需上传证明材料。
   - 全文没有“表单”或“提交入口/在哪里提交”的表述。`填写...` 字段可支撑“填写申请信息”，但无法直接支撑“填写表单提交”这一要点；旧回答只能靠 `/leave` 编造入口，最新回答则是按 `react_v6` 不编造原则拒答。
   - 审计 §4 已指出同类种子缺口还包括 `leave_navigation-010/012/015`；这不是单个模型不稳定问题。

### 1.2 本点要做什么 / 不做什么

**要做（产品侧，TD-496 的 M4 可导航目标收口）**

- 关闭“未上线业务入口被当成功返回”的产品缺陷：M4 C 端没有业务页面，`campus.navigate` 不得对 `/leave`/`/timetable`/`/scores` 返回成功或 route/label。
- 未上线入口不得产生 `nav:` 入口证据、不得进入最终 citations、不得让模型把它当可核验入口输出。
- 保留既有只读工具/权限/租户/ACL/路由协议边界；权限不足仍拒绝，不补造页面。
- 更新因该缺陷存在的旧测试断言（如“请假入口是 /leave。[1]”成功场景），用真实业务场景锁定“不再输出假入口”。

**不在本点做**

- 不在产品 PR 中修改 `evals/fixtures/sample_kb.md`、评测用例、金标、旧报告或阈值；`sample_kb.md` 的 SHA-256 绑定 TD-489 v1–v6 冻结身份（TD-539 已登记），改动需新 fixture 版本与单独确认。
- 不通过改提示词让模型猜测“填写表单提交”，不在没有证据时补写入口/步骤/部门。
- 不新建 C 端请假页面（M5 功能）；不为 `campus.navigate` 造前端路由。
- 不改变 `route_v5` 默认、不修改已冻结的 v6–v9 路由协议/工具匹配、不改变 A12 阈值/分母。
- 不宣称 A12/M4 达标；不把 `leave_navigation-011` 在评测文件未调整时写成“已通过”。

### 1.3 验收（用户确认后按此实现）

1. `campus.navigate` 对 `请假`、`课表`、`成绩` 均返回结构化失败（区分“已登记但未上线”与“未知目标”），`ToolResult.ok=False`，不包含 route/label。
2. 真实回合中不再出现 `/leave` 或 `document="业务入口"` 的 citation；`nav:` 证据不会因失败的导航调用进入证据列表。
3. 当路由仍把问题判为 `navigate` 时，回答按既有 `NO_EVIDENCE_REFUSAL_TEXT`（`暂时没有这方面的信息。`）并以 `CAPABILITY_FALLBACK` 终止；不追加建议、入口或未上线计划（TD-487 口径）。
4. 多意图场景中，知识意图仍正常检索/回答/引用，导航意图单独兜底，互不污染。
5. 权限缺失、未知目标、未上线目标的失败路径均不泄露内部路由、不产生假引用；租户/ACL/只读边界不变。
6. 受影响 harness/业务场景测试、Ruff/mypy/bandit 通过；不跑 195 全量、不改评测契约；`leave_navigation-011` 仍按真实评测口径记录为 FAIL（或待评测侧单独决策），不宣称 A12/M4 达标。

## 2. 根因结论（分层）

| 层级 | 事实 | 性质 |
|---|---|---|
| 产品缺陷（确定） | `_NAV_ENTRIES` 静态暴露 `/leave`/`/timetable`/`/scores`，C 端无对应路由；handler 命中即成功；成功结果变 `业务入口` 引用 | TD-496，必须修，与评测是否改无关 |
| 评测数据缺口（确定） | 种子的 `申请要求` 没有“表单提交/提交入口”事实，但 011 期望 `填写表单提交` + 引用 `申请要求`；最新诚实拒答零引用 | 种子/金标不匹配，不能靠产品代码在不编造的前提下消除 |
| 最新收集路径未知（未证） | 011 token 明显高于同类，疑似 ReAct/多意图路径；collected 无 route/step/events，trace DB 不可查 | 仅记录不确定性，不据此写 case 特判 |

因此，**产品修复可以且应当立即关闭假入口/假引用，但不能单独让 `leave_navigation-011` 以现有金标转绿**；要让该用例在 M4 口径下可判定，需要另立评测数据裁决（见 §8 的待确认项）。

## 3. 候选方案

### 方案 A（推荐）：M4 关闭未上线导航目标 + 单独登记评测种子/金标缺口

**做法**

1. 在 `backend/app/harness/chat_tools.py` 把静态映射拆成“已登记目标”和“当前可上线目标”：
   - `_DECLARED_NAV_ENTRIES` 保留 `/leave`、`/timetable`、`/scores` 的规划元数据（仅内部，不返回给模型/用户）；
   - `_AVAILABLE_NAV_ENTRIES` 为真正已上线、能在前端路由表找到业务页面的子集；**M4 阶段为空**（C 端当前只有登录/首页/聊天/会话页）。
   - `_navigate_handler` 只从 `_AVAILABLE_NAV_ENTRIES` 返回成功；目标在 declared 但不在 available → `ToolResult(ok=False, error_code="NAVIGATE_TARGET_UNAVAILABLE")`；完全未知 → 既有 `NAVIGATE_TARGET_UNKNOWN`。`data` 不返回 route/label。
2. 保持 `_navigate_spec()` 注册与 `campus.nav` 权限不变（不删工具、不新增权限码、不改变 route_v9 的工具匹配规约），但公开描述如实说明“仅返回当前已上线入口；未上线目标返回不可用”，避免能力目录夸大。
3. 由于 handler 失败，`react_loop.py` 现有 `if CAMPUS_NAVIGATE and result.ok` 分支不会执行，`navigate_evidence` 不产生；无需改引用定稿语义、`ref_semantics` 的 `nav:` 豁免保留给 M5。
4. 增加契约测试：`_AVAILABLE_NAV_ENTRIES` 的每个 route 必须在前端 C 端路由表中存在；M4 断言 available 为空，防止再次提前暴露未上线入口。（M5 页面落地后由该契约驱动启用，不维护第二份真值。）
5. 测试更新与新增：
   - `backend/tests/harness/test_chat_tools.py`：`请假`/`课表`/`成绩` 均为 `NAVIGATE_TARGET_UNAVAILABLE` 且无 data；未知目标仍 `NAVIGATE_TARGET_UNKNOWN`；available 必须为空（M4）。
   - `backend/tests/harness/test_react_loop.py` / `test_request_routing.py` / `test_orchestrator.py`：把旧的“请假入口 `/leave` 成功 + 业务入口 citation”断言改为失败兜底；断言无 citation、无 `nav:` 证据、最终为既有兜底文案；权限不足仍 `GUARD_BLOCK`。
   - `backend/tests/business/test_bs_m4_03_react.py`：脚本化真实栈场景覆盖“给出请假入口”不再返回 `/leave`；知识意图与导航意图混答时只有知识引用。
   - 若保留 `ref_semantics` 对 `nav:` 的纯单元测试（未来 M5 使用），注明当前生产路径不可达，不把它当成功路径证据。
6. 文档：`docs/design.md` AI-08/导航段补“M4 无已上线目标时 handler fail-closed；导航结果不进入文档引用”的口径；`docs/tech-debt.md` 更新 TD-496 状态（M4 暴露关闭；M5 启用入口前复核同源契约）；新登记 TD-542（评测种子/金标缺口）；`docs/handoff.md` 与 `README.md` 当前状态回写。不修改任何 `evals/` 文件与旧报告。

**优点**

- 直接消除用户收到 `/leave` 假入口与“业务入口”假引用的产品缺陷；对任何租户/提示词/模型都确定性生效。
- 不改工具清单、权限码、路由协议或冻结评测身份；改动面集中在 `chat_tools.py` + 测试/文档。
- 为 M5 留出清晰启用门：真实页面存在后才进入 available 表，并由契约测试约束。
- 最新失败形态“暂时没有”不需要再改：它就是当前无可用入口且无 KB 入口事实时的诚实兜底，不会产生额外幻觉。

**缺点/成本/风险**

- `leave_navigation-011` 在当前评测文件下仍然确定性失败（`citation_missing:0`），因为它的金标要求种子无法支撑的“填写表单提交”；本方案不通过改评测来“凑绿”。
- 旧测试中依赖 `/leave` 成功路径的断言需要更新；需确认无其他调用方把 `/leave` 当作真实入口（目前前端未消费导航路由）。
- M5 真正实现 C 端入口前，`campus.navigate` 实际上不提供成功入口；这是诚实但能力暂时空置，需在 TD-496 挂 M5 复核项。

**对 spec/design 的影响**

- 不改变 spec 的只读工具/多租户/引用要求；补充 design 的导航目标 availability 口径与失败码，不改 API/DB/SSE 结构、不改 `nav:` 证据未来方案。

### 方案 B：A + 导航不可用时自动回退 KB 检索

**做法**：当 route 判为 `navigate`/page_entry 但目标未上线时，改用同 query 调 `kb.search`/`kb.read_chunk` 生成 KB 答案（例如对 011 检索 `申请要求`），并只用真实 KB 引用。

**优点**：可能让 011 输出“申请要求”字段并带引用，比纯兜底提供更多有用信息；对“入口未建但制度有流程”的用户更友好。

**缺点/成本/风险**：

- 违反当前执行计划边界：TD-494/504 明确 navigate 只走 `campus.navigate`，知识/操作按 `request_kind` 分开；自动跨工具会扩大计划权限面，需要重开协议/权限/审计设计。
- 当前种子 `申请要求` 仍没有“表单/提交”的事实，回退检索也只能回答字段与字数，无法满足“填写表单提交”完整要点；若靠模型补写则回到编造。
- 会把“暂无入口”的问题变成部分无关的制度回答，可能被用户理解为入口存在；影响多意图逐项兜底与引用语义，回归面远大于本缺陷。

**对 spec/design 的影响**：需修改 `request_plan.execution_registry` 与 route_v9/v8 匹配/权限边界，属于独立设计点；本点不选。

### 方案 C（不推荐）：只改提示词/只改评测种子或金标

**做法**：在提示词中禁止输出 `/leave`；或把 `sample_kb.md` 的 `申请要求` 补一句“填写表单提交”，或把 011 金标改成暂无信息。

**优点**：表面改动小；改种子/金标可让单条样本更自洽。

**缺点/成本/风险**：

- 只改提示词非确定性，handler 仍返回 `ok=True` 和 `/leave`，模型换版本/被诱导仍会复现假入口；不符合“确定性产品缺陷用确定性边界修”。
- 改 `sample_kb.md` 会破坏 TD-489 v1–v6 冻结哈希，必须升新 fixture 版本、重跑校准/收集，属于独立评测工件变更；改金标则是 A12 契约变更，需用户明确裁定，不能夹在产品 PR 里“修到通过”。
- 单独改评测不修产品，用户仍会在真实聊天里拿到不存在的 `/leave`。

**对 spec/design 的影响**：只改提示词要新增版本并回写；改种子/金标要新 TD-489 fixture 版本/契约覆盖，工作量与风险均不应混入本点。

## 4. 选择结论

选 **方案 A**。理由：本点唯一确定的、可由产品代码安全修复的根因是 TD-496（未上线导航目标被报成功并变成业务入口引用）；方案 A 以最小改动关闭假入口/假引用，且不破坏工具权限、租户隔离、引用语义和评测冻结身份。方案 B 越过执行计划边界且仍无法弥补种子事实缺口；方案 C 只做提示词非确定性，只改种子/金标则会让产品缺陷留在线上且需独立契约变更。

**同时必须明确**：`leave_navigation-011` 的“填写表单提交”要点与当前 `sample_kb.md` 的 `申请要求` 不一致，属于评测种子/金标缺口；本点不静默修改评测文件，是否在下一版 TD-489 fixture 或 M5 补入口断言，由用户在 §8 D4 单独决定。**本点完成不代表 `leave_navigation-011` 转绿，也不代表 A12/M4 达标。**

## 5. 实现顺序（TDD 红→绿→重构）

1. **先写失败测试**：更新/新增 `test_chat_tools.py`（三入口不可用、未知目标、无 data）、`test_react_loop.py`（导航失败无证据/无引用、fallback 文案）、`test_request_routing.py`（成功参数化改为不可用，权限断言保持）、`test_orchestrator.py`（工具/审计/span 边界）、`test_ref_semantics.py` 仅保留未来纯函数覆盖，不依赖生产成功路径。
2. **实现可用性边界**：在 `chat_tools.py` 引入 `_DECLARED_NAV_ENTRIES` / `_AVAILABLE_NAV_ENTRIES`（M4 为空），调整 `_navigate_handler` 失败码与 `_navigate_spec` 的公开描述；保留 `build_turn_tools` 注册与权限。
3. **核对证据链**：确认失败时 `react_loop.navigate_evidence` 不可达、`evidence` 为空、GENERATE 走既有 fallback 而非生成工具结果；多意图知识意图仍正常。
4. **契约与真实栈业务场景**：新增 available-route 与前端路由同源契约测试（M4 空集合通过）；`backend/tests/business/test_bs_m4_03_react.py` 用脚本化 LLM + 真实栈断言“请假入口”不出现 `/leave`、`业务入口` citation；多意图场景知识引用仍保留。
5. **文档与台账**：`docs/design.md` 补导航 availability 口径；`docs/tech-debt.md` 更新 TD-496 并登记 TD-542/TD-543；`docs/test-plan.md` 注明本点不改评测口径；`docs/handoff.md`/`README.md` 当前状态；审查记录写入 `docs/review-log.md`。
6. **验证门禁**：受影响 harness 测试 + 业务场景；Ruff/mypy/bandit（本地 `.venv` 若无 bandit 如实记录）；不跑 195 全量、不修改 `evals/`。

## 6. 测试策略

- **单元**：`campus.navigate` 三目标均失败且错误码可区分；未知目标；`ok=False` 时无 `data.route`/`data.label`；权限 `campus.nav` 缺失仍拒绝；SPEC/公开描述不夸大。
- **集成（harness）**：`navigate` 路由 + THINK 调 `campus.navigate` → 无 `nav:` 证据、无 citation、`stop_reason=CAPABILITY_FALLBACK`（或既有兜底路径）、最终文案为 `NO_EVIDENCE_REFUSAL_TEXT`；多意图 `[kb_qa, navigate]` → KB 正常回答带真实引用，navigate 项兜底且不共用引用；重复/预算/超时路径不回归。
- **业务场景（真实 PG/Qdrant/TEI）**：`test_bs_m4_03_react.py` 更新“请假入口是 /leave”成功断言为“不可用、不输出 /leave、无业务入口引用”；真实检索问题（如请假审批人）不受影响；不依赖真实模型随机性。
- **契约测试**：available 导航 route 必须存在于前端 C 端路由表；M4 available 为空；M5 加路由前测试红。
- **回归**：`test_ref_semantics.py` 中原 `nav:` 豁免用例仅证明未来基础设施仍可用，不宣称生产已返回导航；`test_request_routing.py` 权限缺失、`test_orchestrator.py` 审计/span 断言同步适配。
- **评测**：不改 `leave_navigation.jsonl`/`sample_kb.md`/旧报告；不把本点当 A12 提分证据。若用户要求，可另开一次针对 011 的诊断收集并记录“无假入口/零引用兜底”，但不计通过。

## 7. 预判技术债（实施时登记 `docs/tech-debt.md`）

| 编号（拟） | 问题 | 处置/去向 |
|---|---|---|
| TD-496（既有） | 本轮只关闭 M4 未上线入口暴露；M5 要真正启用 `/leave` 等页面时，仍需让可用路由表与前端真实页面同源并验证点击可用 | 实施后更新状态；M5 页面落地前由契约测试与复核项承接，不宣称所有导航目标已上线 |
| TD-542 | 评测种子 `sample_kb.md` `### 申请要求` 没有“表单/提交”事实，`leave_navigation-011` 期望“填写表单提交”+引用 `申请要求`；同类 010/012/015 也无对应种子内容 | 已延后/待用户裁定：下一版 TD-489 fixture 或 A12 金标契约变更，需单独立项并重算身份哈希；本 PR 不改评测 |
| TD-543 | 导航成功结果当前会以 `doc_title="业务入口"` 的 `citation` 展示（`nav:` 豁免语义校验），M4 无成功入口不可触发，但 M5 启用真实入口前需明确“入口”是引用还是独立导航动作，避免不可核验引用 | 已延后：M5 入口上线前另立设计；本点不改变现有 `nav:` 基础设施 |

## 8. 高风险确认（用户已确认 D1–D5）

本点涉及**权限/能力可用性、工具失败边界、用户可见引用**，且 `leave_navigation-011` 是否能转绿取决于评测数据决策，需确认后再编码：

- **D1 产品范围**：采用方案 A，M4 将 `campus.navigate` 可用入口表设为空；`请假`/`课表`/`成绩` 返回 `NAVIGATE_TARGET_UNAVAILABLE`，未知目标返回 `NAVIGATE_TARGET_UNKNOWN`，全部 `ok=False`、不返回 route/label；不删除工具、不改权限码。
- **D2 输出口径**：导航不可用时沿用既有 `暂时没有这方面的信息。`（`CAPABILITY_FALLBACK` / `NO_EVIDENCE_REFUSAL_TEXT`），不新增“即将上线”、建议、部门或未来计划；不产生 `业务入口` citation。
- **D3 未来导航引用**：本点不改现有 `nav:` 证据/引用代码，仅确保失败路径不可达；M5 启用真实入口前另评估导航结果展示（TD-543）。
- **D4 评测文件边界**：本点不改 `evals/fixtures/sample_kb.md`、`evals/cases/leave_navigation.jsonl`、评测契约/阈值/旧报告；`leave_navigation-011` 在本点后仍按现有口径 FAIL，标记为评测种子/金标缺口（TD-542）。若希望它在 M4 口径下转绿，请在该 PR 之外单独确认：① 下一版 TD-489 fixture 扩充种子并重跑身份校验；② 修订 011 金标/用例（含 010/012/015 同类项）；③ 保持原样等到 M5 真实 C 端入口落地后再补断言。
- **D5 验证与收口**：先红后绿；验证受影响 harness/业务场景与静态门禁；不跑 195 全量、不宣称 A12/M4 达标；独立审查 0 Blocker/0 Major 后提交 PR，CI 全绿再合并并回写文档。

用户已确认按方案 A 与 D1–D5 实施；本简报保留确认前的设计与风险记录。