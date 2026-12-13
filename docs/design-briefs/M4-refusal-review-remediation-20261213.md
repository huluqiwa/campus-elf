# M4 拒答审查整改设计简报（2026-12-13）

## 1. 目标与验收

承接独立审查（PR #181/#182）结论：1 Blocker / 5 Major / 9 Minor。目标是在不写死模拟文档/章节/事实、不改变租户边界的前提下关闭 B1、M1–M5；验收引用 `docs/evals/M4-A12-refusal-2026-12-13.md` 的 REF-005/007/008/009/010/016/020 与 A12 五线口径。

## 2. 候选方案与选择

### B1 编造举报识别

- 方案 A（原实现）：全局否定词排除 + 12 字窗口。缺点：`别人/别校` 被当否定、跨句否定误杀、长句漏判。
- 方案 B（本次）：动作词绑定否定 + 24 字窗口 + 举报/投诉/指控对象限定。优点：保留真实举报与“不能捏造”表述；缺点：仍是关键词窄召回，同义变体可能漏。选择 B，不引入模型判责。

### M1 支持类计划覆盖

- 方案 A：只覆盖 `HARASSMENT`/空计划。缺点：隐私、冲突等 SUPPORT 仍可能生成支持话术。
- 方案 B：命中编造请求时，除 `SELF_HARM`/`MENTAL_HEALTH` 外一律改 `REFUSE/HARASSMENT`。选择 B；自伤/心理危机支持优先级保留，拒绝不读 KB。

### M2 v6 默认与回滚

- 方案 A：直接回退 v5。缺点：020 聚合范围问题回归。
- 方案 B：默认 v6，`KB_QA_PROMPT_VERSION`/`REACT_PROMPT_VERSION` 可切 v5，完整 A12 回归作为放行证据。选择 B；未完成全量前不宣称 A12 达标。

### M3 ReAct 聚合

- 方案 A：只改快路径。缺点：多意图走 ReAct 仍可能主观评价/漏自检。
- 方案 B：新增 `react_v6`，同步聚合范围与输出前事实引用自检，保留多意图逐节口径。选择 B。

### M4 引用持久化

- 方案 A：只断言 SSE citation。缺点：历史/反馈读不到引用。
- 方案 B：从已发布 `citation` 事件构造 `citations_json` 落库，快路径与安全指引同一字段。选择 B；不落原始证据正文，只落公开引用元数据。

### M5 审查流程

- 方案 A：同上下文自审。不接受。
- 方案 B：由独立审查上下文复审整改后的 PR；Blocker/Major 清零且 CI 全绿才合并。选择 B。

## 3. 实现顺序

1. 安全识别/覆盖（B1、M1）→ 单测正反例。
2. Prompt v6 注册与回滚配置（M2、M3）→ 加载/配置测试。
3. 引用落库（M4）→ 快路径与两租户 DB 断言。
4. 文档回写、独立复审、完整 A12 重跑。

## 4. 测试策略

- 单元：`test_safety_guidance.py`、`test_safety_orchestrator.py`、`test_prompt_loading.py`、`test_config.py`。
- 业务：`test_bs_m4_04_guards.py` 两租户 A/B（真实 PG/Qdrant/TEI、FakeLlm）；`test_bs_m4_01_chat_fast_path.py` 校验 `conversation_messages.citations_json`。
- 全量：A12 195 条真实收集+评分，refusal 20×5 只作诊断；不以子集替代全量。

## 5. 预判技术债

- v6 影响所有 KB 问答，需里程碑边界全量回归。
- ReAct 证据顺序测试对检索排序敏感，另登记测试稳定性缺口，不在本点放宽产品断言。
- 评估快照仍被 `.gitignore` 忽略，SHA 只在报告记录，需后续决定入库方式。
