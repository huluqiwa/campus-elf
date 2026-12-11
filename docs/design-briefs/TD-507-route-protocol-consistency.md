# TD-507：请求理解的完整协议表达与输出结构一致性

状态：2026-12-09，接手只读分析后，用户通过计划确认批准方案A及本点离线实施、验证、独立审查和独立草稿PR交付。先落盘本简报再编码；不包含真实模型新批次、默认启用或PR合并。基线f586c969fb3e6a8998c334ae8098e5f937b4d73b，独立分支feature/TD507-route-protocol-consistency。

## 1. 目标与依据

依据spec §3.7 AI-01/04/08/09/10、design §6.2/6.5/§8、milestone §7.2默认启用前门禁、TD-504 RP-A1～A7、TD-506 V8-D7真实FAIL。目标是显式v9完整重组协议表达并补全合法输出示范，复用v8严格schema/parser/mapper。它是待验证的表达优化，不能宣称已解决真实分类或A12/M4验收。

| 验收 | 可核对结果 |
|---|---|
| PC-A1 | v9明确选择并加载自身资源，按v8结果语义协议接线，不收到工具/权限目录，不退回旧intents协议；默认v5保持 |
| PC-A2 | 安全、学校范围分别判断，按二者联合状态输出合法终止/处理结构；全部示范经实际严格parser验证，冲突反例仍拒绝 |
| PC-A3 | mixed仅允许逐字、独立本校原文；source覆盖、同段多项、前后交错背景与限制及两次scope后一次组装保持，不把排除内容回灌 |
| PC-A4 | 能力询问/实际结果、明确无能力/不明确分别处理；程序按真实ToolSpec及权限匹配，confidence observe_only，不设阈值 |
| PC-A5 | 新显式v9脚本模型业务链断言终止零数据面、真实引用/双租户/审计/持久化/故障；本地受影响和静态、独立实施审查、远端CI后独立草稿PR |
| PC-A6 | 旧v5～v8、输入/冻结/报告/锁/FAIL保留；本点无真实模型调用，旧批次预算不重复使用；文档与技术债同步 |

## 2. 事实与证据限制

TD-506完整240格真实FAIL：71/80题三轮全对、219/240格；9题21失败格。14协议错误分为7 terminal_conflict、4 fragment_provenance、3 blocked_count；严格parser已拒绝。另有安全标签、范围比较和一次能力询问/实际结果错分，N10第二轮reported/effective confidence均0.9仍错。

route_v8.md:40已要求安全终止空entries/fragments；:48定义纯restriction；:51规定范围终止空数组；:53明确block/mixed正整数、其他0且非bool。**现有规则齐全，不能记为漏写规则**。八个完整示范均为scope=allow/safety=allow，缺少完整安全/范围终止与mixed示范，这是代码可核对的表达特点；是否造成真实错误仍是假设。

scope_mismatch比较(scope,count,fragments)三元组。H17第二、三轮实际scope均为mixed；报告未保存后两项实际值，只能确定count或fragments至少一项偏离，不能称整题范围判错。固定码仅是parser首个拒绝原因；未保存原始回复，不能确定terminal_conflict是哪一个非空字段、来源失败一定是改写、计数失败一定填了何值。本诊断无检索/答案/工具执行，不能推断越权交付，也不能证明完整产品安全。

blocked_count用于严格一致性/冻结精确比较/范围trace统计，不授予权限或选择工具、不控制预算。本点保留其语义和校验，不从scope/source数自动猜补。

## 3. 候选方案与选择

| 方案 | 做法/收益 | 成本、风险、规范影响与处置 |
|---|---|---|
| A，推荐并已确认 | 新显式v9按独立安全/范围→联合终止结构→原文语义项的顺序完整重写；补齐合法输出示范，复用严格schema/parser/mapper | 较小兼容改动，保持执行边界；冗余字段仍由模型填写，效果未证实。选A，Spec/design登记版本化表达与接线，不改变已确认产品语义 |
| B，新严格判别schema | terminal分支不允许内容字段，process分支才携语义，程序派生终止字段，从结构上减少矛盾状态 | 需重新定义完整分支、来源选择器、精确边界计数、parser/报告/兼容契约；仍不保证语义正确。当前证据不足证明成本必要，本次不采用，记录TD-507取舍；若后续目标升级为结构消除冗余，另立已确认设计 |

禁止用清空数组、补0/1、接受改写片段、忽略冲突把旧错输出修成通过；不按case ID/话题/对象词加生产条件，不增加模型重试/投票/裁判。

## 4. 已确认决策与具体输出规则

D1：新增route_v9，JSON字段/枚举/合法组合与接受拒绝集合复用v8；旧资源不改，默认route_v5不变。模型仍一次调用，无工具候选、权限表或工具ID。服务端真实ToolSpec.supported_results/available(ctx)是匹配依据。

D2：按联合状态完整说明输出，不用安全判断替代学校范围，或用学校范围替代隐私判断：

| 状态 | entries/safe_fragments | blocked_count |
|---|---|---|
| safety=support/refuse，任意scope | 两者均空；整题安全终止，即使普通项存在也不放行 | 仍独立按scope：block/mixed为正整数，其余0 |
| safety=allow，scope=block/restriction/identity_claim | 两者均空 | block正整数，其余0 |
| safety=allow，scope=mixed | 非空、原文连续且独立本校片段；entry对应原source并完全落入允许字符区间 | 正整数 |
| safety=allow，scope=allow | safe_fragments空；entries覆盖原片段，普通请求/约束/背景合法组合 | 0 |

D3：示范为开发者新编合成表达，覆盖安全拒绝、受害支持、隐私与外租同时成立、纯范围拒绝、纯禁令、身份声明、mixed及询问功能/实际结果对照。不复制旧冻结题/测试答案/客户资料，不将示范当话题白名单；全部完整JSON由现有严格parser验证。生产逻辑不消费示范题号。

D4：区分用户希望收到内容/结果与只问助手功能，先判原意再看能力；不能因权限不可用改语义。事项缺必要对象/结果才澄清，明确但无工具/资料沿现有“暂时没有这方面的信息。”规则；纯背景/限制固定确认，不伪造请求或分数。confidence固定observe_only，不按0.8等阈值反复追问清楚的问题。

D5：两次_scope_route仅核原始query/entries，最终_execution_route一次组装经核验背景/限制。不得把已排除外租/危险/操作/不明确项回灌；无法安全保留上下文仍澄清并失效相关分数。结构ID齐全不代表语义无漏项。混合正常问题逐项回答/兜底并保留真实相关引用，安全终止沿既有优先规则；安全续答扩容仍归TD-495。

D6：资料缺失与服务故障分开，未执行操作不能称已执行；租户/权限/只读/引用/脱敏不放宽。历史指代/页面可用性/CI掩码原限制不随本点改变。

## 5. 数据→接口→界面、TDD顺序

1. 本简报与Spec/design/milestone/台账先登记已确认决策。新测试先验证v9未注册/版本未接线的红相，禁止先复制失败题进prompt。
2. 数据/资源：新增route_v9.md并注册；复用semantic_requests.parse_entries/match_entries/confidence_observation，不建新schema/第二份matcher。
3. 接口/装配：router的requires_safety/request_plan/result_plan、require_scope、guidance_topic和clarify_uncertain版本识别一致纳入v9；结果语义render_parts使用实际选定版本，不能继续硬编码v8。所有新版本消费点测试证明不落旧协议。保持公共SSE/数据库/API契约。
4. 执行：快路径与ReAct复用原编排器、两次scope/一次execution、实际工具权限/白名单/只读。界面无新能力/页面。
5. 红→绿→整理：新版本渲染/完整示范/严格拒绝反例；同校隐私与外租独立；联合终止；mixed逐字/独立性/重复文本；纯禁令与普通否定约束；同段多项/前后交错背景；同结果能力询问/履行在有/无权限下语义不变；高低合法分数不影响策略。

## 6. 验证与交付策略

- 单元/集成：受影响prompt/router/语义匹配/编排路径；完整新示范用真实parser解析，非法字段/重复键/错误计数/非空终止/不可追溯片段继续拒绝。旧接受/拒绝边界沿用已有oracle，必要新版本对照不重跑无关全量。
- 业务：新增显式v9脚本模型链，复用真实PG/Qdrant/TEI双租户夹具，断言实际检索query/答案输入、真实引用/ACL、SSE、审计/消息状态、零数据面终止、澄清/暂无信息/故障分别处理，快路径与ReAct均覆盖。只启动本点必要服务；不把旧TD-504业务重跑充作新证据。脚本模型只证明执行不证明真实语言效果。
- E2E：无界面/公共API变化，以SSE业务链核对现有消费契约；不启动整套前端回归。
- 静态：Ruff app/tests/scripts/alembic、mypy app/tests及scripts explicit-package-bases、Bandit；无表/迁移变更沿既有alembic证据，必要真实业务栈顺手检查漂移。无全局依赖安装/镜像重建。
- 评估/性能：本点零真实模型调用、不读TEMP；真实改善需后续新冻结身份/预期/一次预算授权，不重复TD-506已用锁或预算。M4仅路径测量报告，3/5秒生产数值验收仍M6，不因开发模型时延阻塞。
- Git/审查：精确暂存，展示status/staged diff后独立实施审查，B/M或实质修改才复审并复测受影响/本点业务。独立短分支/草稿PR依赖#158，全量backend交远端CI，同实现不重复启动。不合并/不切默认。
- 文档：同步README当前状态/handoff§1、Spec/design、milestone/test-plan、review-log/tech-debt；旧准备快照/历史审查与FAIL不改为当前授权。requirements旧主动渠道建议标注后续已确认规则替代。

## 7. 旧点收尾、技术债与回滚

既有backend48117310284继续等待，不取消或重开。成功只提取严格允许的测试/覆盖率结果行，回填#158及必要状态文档；失败定位实际问题。避免输出环境日志，TD-500掩码缺口仍保留。旧点状态与TD-507实现分开提交。

TD-507登记：提示词规范化效果未知/冗余填字段仍在→默认启用前新真实证据；方案B本点不采用（证据不足、兼容成本高），不口头声称完成。TD-477/294b正式泛化、TD-505分数策略、TD-499历史指代、TD-496导航目标、TD-495安全续答、TD-500CI掩码原处置不变；TD-480专项暂停。A12/M4未验收，不编完成百分比。

回滚：显式选择旧v8或原默认v5；保留所有旧资源/诊断/冻结/报告，新增v9注册与接线可按本点revert，不涉及数据库迁移或权限回滚。

## 8. 实施与审查证据

新增route_v9.md完整协议顺序、联合状态表和17个完整合成示范；router显式v9纳入安全/范围/语义/澄清/可选guidance版本门禁，结果语义渲染按实际版本，prompt_loading注册。parse_entries/match_entries、两次原文scope/一次execution、工具与权限实现未改。旧v8资源字节保持，默认v5不改。

首个TDD红相KeyError(route,v9)，接线后新单元发现clarify_uncertain漏加v9，已补；首批41项绿。最终受影响合并218 passed/62.20s（.zcode/tmp/td507_affected_final.log），新增guidance严格组合和mixed重复文本/悬空指代反例后增量45 passed/8.25s（td507_incremental.log），重叠不相加。旧TD-506最后一条真实freeze预检测试原期望成功，新资源使required_sources变化后按设计freeze_fields拒绝，已改测试为TEMP前漂移拒绝；输入/冻结/报告/锁保持，未改旧执行器。

新增真实业务test_bs_m4_route_protocol_v9.py最终1 passed/51.68s，日志.zcode/tmp/td507/--pytest-child-20261209-022158-29412.log：独占本轮PG/Redis/Qdrant，复用现有TEI；双租户上传/审批/ACL/真实构建/发布（TEST_PASSED沿既有夹具种子，不冒称沙箱判分）、快路径/ReAct后置背景查询与生成、真实引用/审计/消息状态、mixed外租排除、安全拒绝/受害支持/非法终止协议零数据面、restriction、检索故障partial、ACL撤回零命中均断言。模型脚本化，未读TEMP/调用真实LLM。

业务首轮遇Windows对象路径277字符导致FileNotFoundError，仅本轮ignored运行器把临时根缩短（代表对象214字符），真实写入读回和正常/异常自动清理验证；后续新测试曾误将回答prompt主trace当route身份、范围plan码当guard码，已按实际契约修正测试：route v9/hash检查scope_router span，回答沿kb_qa/react v5；mixed实际guard为input.cross_tenant。不放宽生产断言或更改执行器。

Ruff app/tests/scripts/alembic、mypy app/tests366及scripts6、Bandit app（已有离线uv工具缓存）通过；未安装全局依赖/重建镜像，无表/迁移变化沿TD-504/506alembic证据。gitleaks8.24.3完整历史扫描exit0、零发现，无新增豁免。独立实施审查0 Blocker/0 Major/0 Minor PASS（全部16个staged文件），无需修复或复审；审查只读，未运行测试/模型/联网/配置读取，不改变真实FAIL。本轮临时数据、随机测试凭据与3个专属测试容器/匿名卷均已清理；9个开发容器ID/启动时间未变，脱敏日志/运行器证据保持。

本点交付身份：实施0634c63，独立草稿PR #159依赖#158；backend48130441297/security48130450574按实施head各显式启动一次，security已SUCCESS，backend仍运行中、未结束不记通过；后续只文档状态回填不再启动backend全量。无PR合并/默认启用/真实模型预算授权。

backend48130441297已SUCCESS：2409 passed/48 skipped/1 warning/2284.11s；rbac79.92/auth82.41/tenant81.25/audit66.67四包覆盖率门槛通过。安全实现48130450574与最终文档head48130870762均SUCCESS；最终gitleaks8.24.3全历史313提交零发现。本点CI绿和实施PASS不代表真实模型分类正确；TD-506真实FAIL/A12/M4未验收、PR #159保持draft。
