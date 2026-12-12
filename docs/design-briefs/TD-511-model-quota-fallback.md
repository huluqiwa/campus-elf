# TD-511 补充：主模型额度耗尽 → 降级模型

## 1. 目标与验收

用户原话（2026-12-12）："我本意就是想让你如果 TEMP_MODEL_1 的模型配额如果用完，可以使用
TEMP_MODEL_2 的模型"。上一版（PR #167）把 `.env` 的单值 `TEMP_MODEL` 当成唯一模型，
`TEMP_MODEL_2` 没有被任何代码读取，语义缺失，本简报补做。

验收：

1. `.env` 同时有 `TEMP_MODEL_1`/`TEMP_MODEL_2` 时，主模型＝`TEMP_MODEL_1`，
   降级候选＝`TEMP_MODEL_2`（同一把 `TEMP_API_KEY_1`、同一 `TEMP_BASE_URL`）。
2. 主模型返回**额度耗尽**（HTTP 402，或 429 且错误码明确为配额类）时，不消耗重试次数，
   直接换下一个候选模型重发；重试/退避语义对瞬时限流（普通 429）保持原样。
3. 候选链全部耗尽：每个模型各试一次后失败，不无限循环、不静默回退 `LLM_*`。
4. 流式只在首 delta 前切换；已产出 delta 后一律不切（避免同一回答混两个模型）。
5. 请求显式指定 `model` 时不动候选链（调用方意图优先）。
6. 日志只出现模型名/序号/错误码，不出现 key、base URL 或 provider 原文。
7. 兼容旧写法：只有 `TEMP_MODEL` 时行为与 #167 一致（单模型、无候选）。

## 2. 候选方案

| 方案 | 做法 | 优点 | 缺点/风险 |
| --- | --- | --- | --- |
| A（采纳） | 候选链放 `Settings.llm_fallback_models`（逗号分隔），`OpenAICompatLlm` 持有有序模型列表，按错误分类切档 | 配置可见；适配器单点实现；complete/stream 共用；部署可用 `LLM_FALLBACK_MODELS` 显式给候选 | 需要判断"额度耗尽"；多一个状态（当前模型索引） |
| B | 只在 `Settings` 里把 `TEMP_MODEL_2` 存起来，调用层自行切换 | 改动小 | 散落到 Loop/多处调用点，容易漏流式路径；无法统一日志 |
| C | 依赖 provider SDK 的重试/路由能力 | 代码最少 | 供应商差异大，当前 SDK 无跨模型 fallback；违背"SDK 内建重试必须关闭" |

## 3. 选择结论

选 A。理由：切换点只有"发请求"一处，complete/stream 天然共用；配额判定与既有
`_classify_exception` 同一入口；不改 Loop、不改默认模型与超时。`LLM_*` 路径新增
`LLM_FALLBACK_MODELS`，部署也可用，不需要第二套变量。

额度判定口径：HTTP 402 一律算；429 只在结构化错误码属于
`insufficient_quota / quota_exceeded / billing_hard_limit_reached / insufficient_user_quota /
exceeded_current_quota_error` 时算，其余 429 仍按瞬时限流退避重试。只读状态码与错误码，
不读、不记录 provider 文本。

## 4. 实现顺序（TDD 红→绿）

1. `Settings`：新增 `temp_model_1`/`temp_model_2`，按 `_1 → _2 → 旧 TEMP_MODEL` 去重排序；
   主模型写 `llm_model`，其余写 `llm_fallback_models`；半套仍 fail-fast。
2. `OpenAICompatLlm`：构造接收 `fallback_models`，维护当前索引；`_is_quota_exhausted`；
   `complete`/`stream` 在额度耗尽且（流式）未出 delta 时切档继续。
3. `build_llm_port` 把 `settings.llm_fallback_models` 传入。
4. 测试：dev 两模型链、只有 `_1`、去重；402 切档、429+配额码切档、普通 429 不切、
   全耗尽、流式切/不切、显式 model 不切。

## 5. 测试策略

- 单元：`tests/test_config.py`（配置链）、`tests/harness/test_llm_adapter.py`
  （MockTransport 脚本化 402/429，零网络、零真实睡眠）。
- 装配：`tests/test_app_llm_assembly.py` 未配置用例补置空 `TEMP_MODEL_1/2`。
- 静态：`ruff check`、`mypy app tests`、`bandit -r app`。
- 真实 `.env` 只读核对模型名（不打印 key/base URL）。

## 6. 预判技术债

- 额度判定依赖 provider 的错误码命名，个别供应商可能只给 429 文本；文本不读是红线，
  因此识别不到时会按普通限流重试而不是切档（安全侧偏好，登记复查）。
- 评估/诊断侧 `evals/src/campus_elf_evals/temp_model.py` 仍读单值 `TEMP_MODEL`；
  要同步模型级降级需升版诊断冻结身份（TD-503 先例），不在本次改动内。
- 切档会改变同一会话内回答所用模型；`llm_usage` 记录 provider 返回的实际模型名，
  但"为什么切"只体现在 warning 日志，未落库（可作为后续观测项）。

## 7. 高风险确认

涉及 AI 运行时（模型选择、重试语义）：按用户 2026-12-12 明确指令直接实施；
默认模型、超时、熔断阈值不变，密钥/日志红线不变。
