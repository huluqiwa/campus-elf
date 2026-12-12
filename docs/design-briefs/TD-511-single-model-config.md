# TD-511 单套模型配置统一（本机 `.env` 即运行时配置）

日期：2026-12-12。状态：已获用户明确指令（"`.env` 只保存那一套配置，统统给我用这套配置"）。

## 1. 目标与验收

**背景事实**：仓库根 `.env` 的模型配置只有一套——`TEMP_API_KEY_1` / `TEMP_BASE_URL` / `TEMP_MODEL`（另有两条无人读取的 `TEMP_MODEL_1` / `TEMP_MODEL_2`）。评估（`evals/src/campus_elf_evals/temp_model.py`）与三个诊断脚本本来就只读这组变量；后端运行时只读 `LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL`，因此本机后端启动后实际处于"模型未配置"（`LLM_NOT_CONFIGURED`），聊天链路跑不通真实模型。

**目标**：开发/测试环境里，后端运行时、评估、诊断三处共用 `.env` 这一套值；不再维护第二套变量、不再做多 key 池。部署环境（staging/production）仍只认 `LLM_*`，且启动即拒绝 `TEMP_*`，避免把开发端点带上线。

**验收**：

1. 只配 `TEMP_API_KEY_1`/`TEMP_BASE_URL`/`TEMP_MODEL` 三项 → 后端 `Settings.llm_*` 被回填，`build_llm_port` 返回适配器；
2. 三项缺任意一项 → 启动失败，报错点名 `TEMP_*` 成组；
3. 两套同时存在时 `LLM_*` 优先（部署/e2e 的显式注入不被 `.env` 覆盖），`TEMP_*` 只补充"未设 `LLM_*`"场景；半套 `TEMP_*` 仍 fail-fast；
4. staging/production 出现任一 `TEMP_*` → 启动失败并指明改用 `LLM_*`；
5. 既有 `LLM_*` 行为、URL 卫生、占位值检查、`hide_input_in_errors` 全部不变；
6. 完全不配模型（CI 就是这种情形）→ 仍然 fail-closed 到"未配置"，不报错、不联网。

## 2. 候选方案（≥2）

| 方案 | 做法 | 优点 | 缺点/成本 |
|---|---|---|---|
| **A（选中）** | 后端新增 `TEMP_*` 三个隐藏字段，仅在 development/test 回填 `llm_*`；`LLM_*` 显式存在时优先，部署环境出现 `TEMP_*` 直接报错 | `.env` 密钥文件一字不改，零漂移；评估/诊断零改动；生产语义不变；e2e/部署注入 `LLM_*` 不受影响 | `TEMP_*` 名字进入后端设置，需要在文档里说明"它不是临时池，就是本机唯一配置" |
| B | 把 `.env` 的 `TEMP_*` 改名为 `LLM_*`，并让评估/诊断改读 `LLM_*` | 命名最干净，与生产完全一致 | 要重命名用户 `.env` 里的密钥（写操作风险）；`temp_model.py` 的 SHA-256 被三个诊断的冻结清单（v1.1）绑死，改 loader 会触发 `temp_loader_drift`，需要再次升版冻结并解释身份漂移；影响面最大 |
| C | 不动代码，在 `.env` 里把同一组值再抄一份 `LLM_*` | 零风险 | 两份值必然漂移，正是用户这次要消除的问题；拒绝 |

## 3. 选择结论

选 **A**。一份文件、一份值、一处改动；生产侧用"启动即拒绝 `TEMP_*`"堵住误用，而不是靠自觉。B 需要动密钥文件并重冻三个诊断的加载器身份，收益只是命名好看；C 直接违背诉求。

不修改 `docs/spec.md`/`design.md` 的运行时契约：`LLM_*` 仍是部署环境的正式配置项，本次只是补一条开发期来源。

## 4. 实现顺序（TDD）

1. **测试先行**（`backend/tests/test_config.py`）：dev 回填成功、缺项失败、两套并存失败、staging/production 拒绝、URL 含凭证仍被拦、完全不配仍为未配置。
2. **配置实现**（`backend/app/config.py`）：新增 `temp_api_key_1`/`temp_base_url`/`temp_model` 字段 + 回填校验器（定义顺序放在 `_validate_llm_config` 之前）。
3. **文档**：`.env.example` 注释、`docs/handoff.md` §2、`docs/tech-debt.md` 台账（TD-480 改判、TD-511 登记）。

## 5. 测试策略

- 单元：上述 6 条配置用例（`Settings(_env_file=None, ...)` 隔离，不读真实 `.env`）。
- 装配：`build_llm_port` 在回填后返回适配器（沿用既有 `tests/test_app_llm_assembly.py` 的构造方式，不新增真实网络调用）。
- 业务场景/E2E：本点不改对话链路，不新增真实模型调用；e2e 仍走 `E2E_LLM_*` 注入（宿主导出时才有真流式弧）。

## 6. 预判技术债

- TD-511：`TEMP_*` 的命名与"唯一配置"语义不符（历史名字沿用自多 key 池），M6 部署硬化时统一改名或抽成 `[llm]` 配置段，避免下一位接手者误以为还有临时池。
- 用户 `.env` 里的 `TEMP_MODEL_1`/`TEMP_MODEL_2` 目前无任何代码读取（闲置行），本次不删不改，等用户决定是否接给 judge 或删除。

## 7. 高风险确认

用户 2026-12-12 明确指令：`.env` 只有这一套模型配置，全部组件都用它。本方案不引入静默回退（缺项/并存/部署环境一律启动失败），不触碰租户、权限、审计与密钥落盘方式。
