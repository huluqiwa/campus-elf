# TD-501 — 路由返回不合法时，只记录固定错误原因

状态：2026-12-08用户明确“好，继续”，已授权按两份更新方案顺序实施。本点先行；此前用户同意“用已有失败结果找共同原因，整理
统一修改方案”；这不等于批准新的生产护栏改动或第二次真实模型预算。

## 1. 目标与验收

依据spec AI-01/09、milestone §7.2 TD-501、TD-497失败报告与用户禁止话题补丁
要求。本点只回答“哪条协议检查未过”，不修分类、不宽松接收错误回答。

| 验收 | 可核对结果 |
|---|---|
| PD-A1 | 同一输入在修改前后得到相同接受/拒绝结果；成功计划、调用数、权限、默认版本不变 |
| PD-A2 | 每个拒绝出口有固定闭集原因，诊断区分模型调用故障、协议失败及合法语义错分 |
| PD-A3 | 错误码不含原文、字段值、工具ref、数组下标、异常正文、URL、密钥或推理 |
| PD-A4 | 诊断失败仍保守终止，不补字段、不转knowledge、不重试、不保存原始响应 |
| PD-A5 | 历史v1报告及其protocol_error保持原样；新入口/报告版本明确，旧批次15格不回填猜测原因 |

## 2. 已知证据与未知项

TD-497保存了120格中的15格protocol_error。`router.py:_parse`的各失败分支
都返回None，`route`再转为统一fallback；`signature`把unavailable记成null。
因此历史报告无法区分JSON、字段、query来源及kind/ref/name组合失败。
这是可由源码确定的观测缺口，不能据此认定15格都由某一字段引起。

## 3. 候选方案

| 方案 | 做法 | 收益 | 成本/风险与文档影响 |
|---|---|---|---|
| A 保留现状 | 只记protocol_error | 零代码变化 | 继续无法定位，后续容易盲修；不选 |
| B 同一校验流程返回固定失败码（推荐） | 在现有各拒绝出口给固定枚举，保持所有谓词及先后顺序 | 不泄露原文，能定位规则层面；不重复实现解析器 | 要证明接受集合不变，更新内部诊断与报告版本；本简报先确认 |
| C 保存原始模型输出后分析 | 落盘全部响应 | 定位直接 | 暴露输入、推理或敏感内容，违反已有隐私边界；不选 |
| D 另写一个宽松诊断解析器 | 宽松读错数据再打标签 | 少动生产解析器 | 第二份规则会漂移、错把非法数据当有效，拒绝 |

选择B。拟让同一内部解析函数产生“合法计划或固定失败原因”，旧`_parse`保留
原签名和返回语义作为兼容包装，只有诊断读取新结构。不存在旁路重解析器。

## 4. 具体设计（待实施确认）

- 内部结果保存`outcome | None`和`failure_code | None`，恰一项有值；成功不得
  附失败码。RouterOutcome可新增默认None的内部字段承载协议原因，不改SSE。
- 严格检查的谓词、顺序、JSON抽取策略、重复键拒绝、版本回滚入口全保持。
  重复键仍由同一hook拒绝，仅用专用内部异常区分，不输出重复键名或原始异常。
- 初始闭集：`json_missing/json_invalid/json_duplicate/root_type/top_fields/
  scope_value/safety_fields/safety_value/safety_combination/fragment_type/
  fragment_provenance/blocked_count/intents_type/terminal_conflict/mixed_fragments/
  intent_fields/intent_name/intent_query/intent_query_provenance/intent_confidence/
  request_combination/empty_intents/mixed_query_provenance`。每个现有拒绝出口归
  入一项；实现前用出口清单核对完整性。新增非预期异常仅`internal_error`，不是
  protocol标签，不能扩大枚举到任意provider文本。
- 多处同时非法时只报当前校验顺序遇到的第一项，称“首个拒绝原因”，不能称
  所有错误，更不能由此推断模型思考原因。不记录用户query或字段值以“解释”码。
- 调用超时/鉴权/provider故障走已有LlmError码；有效但语义错误计划沿既有
  expected/actual对照，不用协议码掩盖分类错分。
- 新诊断报告schema v2增加`protocol_failure_code`，保留v1只读兼容，不修改
  已存v1报告与冻结清单。新冻结manifest绑定改后的解析器身份，旧manifest检测
  漂移应拒绝，不能关闭哈希检查来重放旧批次。

## 5. 实施顺序与测试策略

1. 数据：枚举、内部解析结果、出口映射清单与v2报告字段；无DB/外部接口/UI变更。
2. TDD：各失败出口构造红例；正常/拒绝/安全/范围/mixed/v1～v6兼容用例。
   修改前后对同一离线输入语料比对计划及可接受集合，必须一致；旧校验覆盖与
   新码一一核对，不以只断言码存在替代拒绝结果。
3. 同一router/API兼容包装接入诊断；验证非法输入零检索/零生成、不放宽fail-closed。
4. 诊断业务链用HTTP传输stub检验JSON/协议/调用故障分开、报告原子落盘/脱敏；
   旧TD-494真实知识库链不因纯解析观测变化重跑，若改到分派则追加该链。
5. 受影响子集+Ruff/mypy/Bandit，模型/迁移不变沿已验证alembic证据；独立实施
   审查；一个功能分支/PR。仅新码/报告版本，不能把此点宣称分类准确率已改善。
6. 不调用真实模型。下一点TD-502先完成离线实现/审查，再另提真实验证预算。

## 6. 取舍、去向、回滚与确认

首个失败码颗粒度有限，字段组合细因不全列；若仍不足，扩固定子枚举需版本化
并登记台账，不保存响应原文补足。台账TD-501继续追踪本点；跨回合/导航/安全
续答问题沿TD-499/496/495，不同时实施。TD-497历史FAIL不改，TD-480暂停。

回滚本点解析观测增量与报告v2装配，保持旧schema和fail-closed；无迁移、工具、
权限、提示词或模型配置变更。默认route_v5保持，不合并已有PR。

本点触及安全/租户解析代码，按AGENTS §11需先确认本简报再编码。确认只覆盖
不改变接受/拒绝结果的错误原因观测，不包含自动修复协议、真实模型预算或上线。

独立设计复核（2026-12-08）：0 Blocker / 0 Major / 0 Minor PASS。仅只读文档/源码/已有结果核对，无测试/模型/.env；不替代实施确认或后续真实效果验证。两点仍按TD-501→TD-502顺序单点推进，当前未编码。

## 7. 实施授权

用户已在请求澄清与示例需求写明后明确继续，授权TD-501→TD-502逐点实施。当前分支codex/td-501-protocol-diagnostics以490c7b9为基线。无需重复确认；不发新真实模型请求。TD-502本地方案/Spec变更保留，不能夹带其生产改动进本PR。

## 8. 实施与验证证据（2026-12-08）

- 实现：`backend/app/harness/router.py`同一严格校验器返回互斥结果，旧_parse包装保留；所有现有拒绝出口映射固定枚举，重复键专用异常不携键名。RouterOutcome内部字段不接SSE/trace。默认版本、提示词、工具/权限、判定谓词与顺序不变。
- `backend/scripts/request_kind_diagnostic.py`新写`request-kind-report-v2`，每格新增可空`protocol_failure_code`；只有解析器拒绝才填码，provider故障/非预期内部异常分开。既有SDK响应tool_calls/finish_reason门禁保留，其protocol_error不伪造解析器原因，字段保持null；本点不改这些响应门禁。
- 历史冻结manifest未改；因此当前CLI在TEMP加载及HTTP前因source_drift停止。下次真实诊断须另冻结新版身份与预算，不可复用TD-497授权。测试仅内存当前身份配合MockTransport；未落新授权清单或读取.env。
- 修改前以490c7b9解析器生成`backend/tests/harness/fixtures/route_protocol_pre501.json`，338格覆盖v1～v6正常、类型/缺字段/组合变体、安全/范围终止及mixed；新实现逐格比较接受集合和完整成功计划（只排除新增默认空字段）。未把旧代码复制成第二解析器。
- 最终受影响合并运行：**305 passed / 59.57s**，日志`.zcode/tmp/td501_affected_final.log`，包含固定错误码、旧路由/安全/范围/请求计划，以及HTTP stub→真实SDK/路由→report-v2业务链。后续仅测试类型标注修正，重跑本测试文件结果另附，不与305叠加。
- Ruff通过；mypy app/tests **355文件**通过，诊断脚本/对应测试2文件通过；Bandit app通过（现有nosec提示无新findings）。无模型/迁移/DB分派变更，沿TD-494已落盘alembic无漂移证据，不重复重建或启动真实KB链。
- 文件清单：上述2实现、`backend/tests/harness/test_route_protocol_diagnostics.py`、oracle JSON、`backend/tests/test_request_kind_diagnostic.py`、本简报及README/handoff/milestone/test-plan/review-log/tech-debt。TD-502本地Spec/design和方案增量不在暂存实施范围。
- 本地编排正确不代表模型分类改善或A12/M4通过。首码不能列出全部问题，也不能补历史15格原因；后续真实验证前按TD-501/502复查，其他质量缺口TD-499/496/495/500维持原处置。
- 独立实施审查：0 Blocker / 0 Major / 0 Minor PASS，只读核对完整暂存差异、oracle来源与旧冻结保护，无重复测试/模型/.env。后续仅状态回填无需循环复审；尚未commit/push/PR/合并。
- 测试类型标注修正后本文件45 passed /10.50s；不与305项叠加。
