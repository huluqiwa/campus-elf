# TD-495：安全续答扩容 / 合法续答不足收口

状态：2026-12-10，TD-495 修正版本地实现已审；原 d654077 的四个backend路径提取到 feature/TD495-safety-publication（依赖1e1e64e），未夹带其他后续功能点。交付与真实业务门禁未完成，不能声明TD-495原F4全部关闭。

## 1. 目标与验收（修正版，当前活动契约）

**引用**：spec AI-01/04/08/09/10、design §5.8/§6.2/§6.5、milestone §7.2、TD-444/445/446/449/469 真实证据。

TD-495 只处理现有安全协议下的合法续答质量，不修改安全类别、动作组合或 guidance topic 闭集。

| 编号 | 要求 |
|---|---|
| C495-1 | 对现有安全类别/动作组合的固定话术做版本化契约与完整性校验；不新增 `SafetyCategory`，不以数量凑验收 |
| C495-2 | 对现有五个合法 `SafetyGuidanceTopic` 提供固定拒绝前言、最小必要知识库查询、回退话术和版本号 |
| C495-3 | 首个可见事件前校验续答：固定前言存在、正文引用标记集合与真实 citation 事件集合完全相等且非空、无超范围标记；失败回退到不含学校事实的固定拒答 |
| C495-4 | 校验失败不发布原续答正文、不发布不匹配 citation、不把原危险请求送入检索/生成 |
| C495-5 | 现有五主题安全业务测试与新增无 citation 回退反例通过 |
| C495-6 | 静态门禁（Ruff/mypy/Bandit/alembic check）全绿 |
| C495-7 | 独立审查 PASS（0 Blocker/0 Major） |

**不做**：不改变 v5 默认、observe_only、TD-506/508 历史结果；不新增安全枚举、prompt/schema 字段、工具或模型调用预算。

## 2. 候选方案与选择（修正版）

| 方案 | 做法 | 优点 | 缺点/风险 | 结论 |
|---|---|---|---|---|
| **A：现有五主题契约 + 发布前确定性校验（采用）** | 从既有五主题表派生版本号、查询、固定前言和回退话术；续答正文与 citation 事件全部缓冲，发布前要求正文 marker 集合与 citation 事件集合完全相等 | 不改闭集协议；避免固定前言先发后发现引用缺失；可审计、可回退 | 续答首 token 会等待完整引用定稿 | **采用**，直接修复引用/话术不完整风险 |
| B：仅增加静态话术数量 | 增加更多安全类别或更多未接线模板 | 代码表面变化小 | 会绕过现有 SafetyCategory/SafetyGuidanceTopic 闭集，形成第二真值源或协议漂移 | **不采用** |
| C：继续让内部快路径事件直接透传 | 不做发布前缓冲和校验 | 延迟低 | 引用缺失时已经无法撤回“下面是学校规定”，违反 fail-closed 输出要求 | **不采用** |

## 3. 选择结论

采用方案 A：
- 不新增 `SafetyCategory`、`SafetyGuidanceTopic`、prompt/schema 字段或工具。
- 不复制现有安全类别话术；契约从既有 `guards/scripts.py` 五主题表派生。
- 续答首个可见事件前完成：固定前言、正文 marker、citation 事件集合的确定性校验。
- 校验失败只发固定拒答回退；内部检索/生成错误仍发脱敏 error，不伪装为无资料。

此前“新增 ≥10 类安全话术、`prompt_files/safety_scripts_v1.md`、`safety_validator.py`”属于已废弃候选方案，不是当前验收要求。

## 4. 实现顺序（当前活动契约）

1. **安全续答契约** (`backend/app/harness/safety_guidance.py`)
   - 从既有五主题表派生版本化契约，不建立第二套类别真值源
   - `SafetyGuidanceContract`：topic、version、query、prefix、fallback
2. **发布前确定性校验**
   - 续答正文必须以固定 prefix 开始
   - 正文 marker 集合必须与真实 citation 事件集合完全相等且非空
   - evidence_count 已知时拒绝超范围 marker；未知时仍逐个检查正整数并要求集合精确相等
   - 失败回退到固定拒答；不发布原正文或不匹配 citation
3. **Orchestrator 接入**
   - 缓冲内部续答事件，首个可见事件前完成校验
   - 正常发布 prefix/正文/citation/done；失败只发布固定拒答和 done
   - 内部快路径错误仍发布脱敏 error，不转成“暂无信息”
4. **测试**
   - 单元：五主题闭集、版本契约、空引用、前言不匹配、超范围、正文/citation 集合不一致
   - 集成：完整安全续答链路与无 citation fail-closed 回退
   - 业务：复用 TD-444 五主题真实链路（需真实依赖可用）

## 5. 测试策略（当前活动契约）

| 层级 | 覆盖 |
|---|---|
| 单元 | 五主题闭集、版本契约、固定前言、空引用、重复/非正/超范围 citation、正文 marker 与 citation 事件集合不一致 |
| 集成 | 安全终止→固定查询→内部续答→发布前校验→SSE meta/step/delta/citation/done；校验失败固定拒答回退 |
| 业务场景 | 复用 TD-444 五主题真实链路（需真实依赖可用）；本地依赖缺失时明确 skip，不宣称通过 |
| 评估 | Ragas 不在本点；既有安全评估契约和历史报告不改 |

## 6. 预判技术债（当前活动契约）

| 项 | 处置 |
|---|---|
| 话术模板需随安全政策更新 | 既有 `guards/scripts.py` 是生产唯一真值源；本点契约版本号与五主题完整性测试随代码回滚 |
| citation 事件与正文 marker 发生漂移 | 首个可见事件前要求集合精确相等；失败回退，不发布不匹配正文/引用 |
| 真实业务链依赖 TEI/Qdrant/PG | 五主题本地完整复测5/5；首次4/5失败原因未定位，保留记录并在M4默认启用前复查稳定性；CI无TEI不能代替本地业务证据 |

## 8. 契约冲突与修正版范围（2026-12-10，已确认）

复核现有 `router.py` 与 `guards/scripts.py` 后发现，原始候选中的“新增 ≥10 条安全类别”与当前已确认安全协议冲突：

- `SafetyCategory` 是已确认的闭集；`VALID_SAFETY_PLANS` 对 action/category 组合做严格校验。
- `SafetyGuidanceTopic` 也是闭集，目前仅允许 `forged_proof`、`library_return`、`dorm_access`、`campus_network`、`exam_integrity` 五个合法续答主题。
- 任意直接新增类别或第六个 guidance topic 都会改变 prompt/schema、parser 和 fail-closed 边界，不能在本点静默决定。

用户已确认本修正版范围：

1. **不新增 `SafetyCategory`，不新增 `SafetyGuidanceTopic`，不放宽 `VALID_SAFETY_PLANS`。**
2. C495-1 仅对现有安全类别/动作组合的固定话术做版本化整理与质量校验；不以数量凑验收。
3. C495-2 针对现有五个合法 `SafetyGuidanceTopic` 提供“固定拒绝前言 + 最小必要知识库查询 + 引用完整性”的结构化契约。
4. C495-3 对固定前言和知识库续答结果做确定性校验；校验失败时回退到现有 fail-closed 固定话术，不把危险原文送入检索/生成。
5. 现有安全类别已有模板不重复造第二套真值源；生产接线继续使用 `safety_response_script()` 和 `safety_guidance_*()`。

此前“新增 ≥10 类安全话术、`prompt_files/safety_scripts_v1.md`、`safety_validator.py`”属于已废弃候选方案，不是当前验收要求。
