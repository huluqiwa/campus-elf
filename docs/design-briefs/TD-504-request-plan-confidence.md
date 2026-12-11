# TD-504 — 请求理解、工具匹配、逐项覆盖与置信度观测

状态：2026-12-08，用户在阅读完整链路后明确“按你说的做”，已授权本方案单点实施及离线验证/审查。无需再次确认v8、工具匹配、覆盖与分数观测；不挪用已用完的TD-503单批授权，不新增真实模型调用。

## 1. 目标与可核对验收

依据spec AI-01/08/09/10、milestone §7.2 TD-494/RK-A2、TD-503一次真实FAIL及用户禁止知识库硬绑定/要求缺信息时澄清的指令。

| 验收 | 要达到的行为 |
|---|---|
| RP-A1 | 模型只输出各项诉求的语义，不返回或选择工具ID；程序使用当前真实ToolRegistry.available(ctx)和声明的结果类型匹配 |
| RP-A2 | 分开“想要内容/结果”与“问助手有没有能力”；公开文档内容、已授权证据、页面入口、实时业务记录与状态变更分开 |
| RP-A3 | 安全放行的每个服务端原文片段都有处理条目，不明确项保留为澄清，否定约束不转执行；不宣称结构覆盖等于语义零漏项 |
| RP-A4 | 置信度合法性检查之外，诊断报告记录每项自报分数及其实际判断对错，闭合schema、可空映射状态；历史无分数保持未知 |
| RP-A5 | 本点confidence仅观测，固定observe_only；不拍0.8阈值、不根据未校准分数自动追问/放权；高分仍必须通过所有硬校验 |
| RP-A6 | 一次分类调用，新协议显式v8；旧v5/v6/v7和默认v5保留，安全/范围终止、权限/只读、引用/故障/无资料区别不变 |
| RP-A7 | 受影响单元/集成/新增真实业务链/静态与独立实施审查，后续真实效果另冻结身份/样本与运行方案；不为4题加关键词或拷原题进提示词 |

## 2. 证据与不能推断的事

- TD-503真实180格完整，56/60稳定、170/180逐格，10格均request_mismatch：知识被判操作、实际证据请求被判能力询问、混合项遗漏、页面入口能力误绑kb.search。无协议错误不代表语义正确。
- v7让同一模型同时从当前候选选kind/ref，服务端valid_request只检查组合/候选存在，无法检查“页面入口”和“文档检索”的语义错配。它是结构检查，不是语义正确性证明。
- 当前confidence由模型自报，服务端只检查0～1，不参与任何阈值/澄清分派。TD-503签名报告有意未存confidence，不能给历史失败补分或认定高分/低分。
- 提示词已有逐项/不明确规则及示例，继续尾部加句或只给4题加例子不构成通用修复。也没有证据证明新增字段一定能消除错分、或必须增加第二次模型调用。

## 3. 候选方案

| 方案 | 做法 | 收益 | 成本/风险/结论 |
|---|---|---|---|
| A 继续v7加例子并设0.8阈值 | 现有模型直接选kind/ref，低分追问 | 小改动 | 自评分未校准，可能高分错/低分对，无法阻止工具语义错配或漏项；不选 |
| B 结构化诉求→服务端匹配，置信度先观测（推荐） | 模型不见工具目录，只判想得到的结果；程序按声明/权限落位；服务端片段ID覆盖，诊断保留分数 | 收窄模型可直接决定的执行结果，保持一次调用；后续能验证分数 | 新v8协议/ToolSpec元数据/两loop适配；理解仍可能错误，同片段漏项仍需真实证据；选B |
| C 拆分模型+分类模型+复核模型 | 分阶段多次调用/投票 | 可分别检查 | 未证明必要，调用/延迟/故障增加，复核可能重复同错；当前不选，若B实证仍不足再比较 |
| D 按公告/入口/那个等词写规则 | 针对样例直通 | 眼前容易过题 | 绑定业务/措辞、不能泛化，违背用户要求；拒绝 |

选择B。新版本完整说明各字段与通用对照，示例避开旧冻结原题，不把分类规则写成对象关键词。Spec/design以“拟议变更、待确认”记载；确认后才转已确认决策并编码。

## 4. 单次调用的输入和输出

### 4.1 原文片段与关系

服务端按输入现有段落/换行/中英文分号形成带稳定ID的**结构片段**，保留全部字符与顺序；同一user数据区只传这份可无损还原完整本轮输入的有序片段，不另复制一份全文增加token。模型仍能看到全部片段及上下文，不能把分隔符当意图判断。没有分隔符就保留一个片段；不按业务名词/动词拆句，不改写或拼接原文。

模型对每个被安全/范围放行的片段返回entries，每项包含source_id、原文连续query、role、request_mode、desired_result与confidence；一个片段允许多项。role为request/constraint/context；request_mode为fulfill/ask_capability/unclear；constraint/context的mode/result/confidence固定null，不能伪造执行。request的confidence必须为0～1数字，mode/result必须符合下述闭合组合：fulfill只配document_content/authorized_evidence/page_entry/live_business_record/state_change/other_clear_result；ask_capability可配前六种或capability_catalog；unclear只配unspecified。

服务端检查每个应处理source_id均有条目、无未知ID或完全重复条目（同source_id/query/role/mode/result）、不串片段query；同ID对应不同子项合法。漏ID整体协议不可用，不自行猜补成知识。一个片段含多诉求时仍由模型拆分，保留完整上下文解释否定/引用；role/拆分仍可能理解错，**ID齐全只证明结构片段没被省略，不能证明所有语义诉求已覆盖**。测试必须同时有同段多项、跨段指代、否定约束与普通上下文，不能只测带分号的题。

片段ID在调用前对护栏净化后的本轮输入生成，不依赖模型尚未返回的safe_fragments。安全/范围终止时entries为空，不强迫模型回显危险原文。mixed返回后沿用输入ID，仅检查与已验证safe_fragments相交的允许片段，query还必须完全落在允许片段；不创建要求模型回填的新ID，也不要求被排除原文有处理条目。不能用覆盖要求把外租/危险内容带回检索。后置范围净化若改变query，原语义和score失效，按已确认uncertain策略处理，不复制原高分或恢复排除项。安全/范围策略不因新role/context标签弱化。

### 4.2 诉求语义不包含工具ID

request_mode表示“要求得到结果”“询问助手能力”“本轮无法还原诉求”。desired_result闭集：document_content、authorized_evidence、page_entry、live_business_record、state_change、other_clear_result、capability_catalog、unspecified。document_content仅限从已发布/获授权学校资料中检索、查阅或解释内容，不泛指一切会产生文字的任务；录音转写、生成图片等明确的其他结果不能塞进该类。

| 诉求 | mode/result | 后续处理 |
|---|---|---|
| 资料中的内容、规则、解释、公开通知，即使含当前/本周/最新等时间限定 | fulfill/document_content | 知识检索，资料是否存在交后续判断 |
| 展示/解释本回合已取得的授权证据 | fulfill/authorized_evidence | 沿知识/证据白名单路径，不能回答成“我有这个能力” |
| 明确要求页面入口 | fulfill/page_entry | 仅当前可用工具声明支持入口时匹配导航，否则不能执行/暂无信息 |
| 实时个人业务结果 | fulfill/live_business_record | 当前无对应工具，不以链接/资料代替 |
| 提交/更新/删除或控制设备等状态变更 | fulfill/state_change | 当前无写工具，保留不能执行边界 |
| 诉求明确，但结果不属于以上类型，例如转换一份输入产物 | fulfill/other_clear_result | 固定不可匹配，按无能力规则说明暂无信息，不要求用户重复解释 |
| 问助手能否做到某结果 | ask_capability/对应result | 服务端核对同种结果能力，不能从“能搜索”推成“能查询业务状态” |
| 开放式能力目录 | ask_capability/capability_catalog | 当前真实可用公开能力目录 |
| 诉求对象/结果无法确定 | unclear/unspecified | 版本化固定澄清，逐项保留，不触发工具/答案模型 |

“可以/帮我/查”不决定mode；模型要看整句期望结果。上述枚举是版本化协议，不能由租户文档或用户指令新增。模型只看到固定结果类型定义和用户问题，**不接收本轮工具候选表或权限可用性**，避免先按缺工具改写用户本来的诉求；安全/范围仍同次独立判断。

## 5. 服务端工具声明与确定性匹配

在真实ToolSpec内新增版本化supported_results（默认空，仅v8消费），与public_description/权限同源：kb.search只声明document_content，kb.read_chunk只声明authorized_evidence，campus.navigate只声明page_entry。写入/实时业务记录当前均无声明；新工具必须显式登记结果类型，不能从工具名或自然语言描述猜权限。

匹配器只消费合法mode/result及同一available(ctx)的受限声明，生成既有执行计划；不按问题业务词选工具。能力询问只看所问result，目录只在明确目录诉求时返回；无导航候选时不能借用文档搜索。other_clear_result对fulfill和ask_capability均固定不可匹配，禁止工具声明该兜底类型、unspecified或capability_catalog，不能作为“万能工具”入口；新增明确能力须新增版本化结果类型和真实工具声明。匹配不到按已确认无能力策略，不自动找替代办理路径；同种结果出现多个不同工具时本点保守判不可唯一匹配，不随意取第一个，后续工具扩容前另设计消歧。

这是工具结果类型契约，不是学校业务清单；不增新工具/权限/导航页。TD-496已知入口目标可用性仍未修，不因此宣称所有导航页面真实存在。实际工具执行器继续检查权限/schema/租户/引用白名单与只读。

## 6. 置信度如何处理

本点把每个request的自报confidence从“仅结构合法”扩为可核对的诊断观测。只保存闭集unit ID/自报数字/mode/result/判定匹配布尔与固定状态，不落模型理由、原始响应、敏感原文、工具参数、用户PII或密钥。

confidence语义是该unit的mode/result联合判断自信程度，非校验后的概率，不能混作工具可用性、答案相关性或整题成功率。安全/范围/工具权限/结构覆盖是独立硬规则；高分不能放行非法组合，漏掉的unit没有分数也不能用其余高分掩盖。

诊断逐项身份与对齐采用以下固定规则，不能用模型裁判或语义相似度“挑最好的一项”来对齐：

- 冻结新版本gold为每项分配gold_unit_id/source_id/逐字query/role/mode/result；不覆写TD-503旧gold。预测条目由服务端分配`attempt_id + parsed_ordinal`唯一ID；该ID只标识本轮条目，不冒称跨轮语义身份相同。
- 对齐锚点为source_id及仅去既定两端空白/标点的query。**不以预测mode/result是否正确来选匹配对象**；同一锚点恰好一条gold/一条预测时映射，role/mode/result错误仍能与gold对应，记aligned且correct=false；全部正确才correct=true。
- 一个片段多条不同query分别匹配。相同锚点多条gold或预测且不能唯一配对，记alignment_ambiguous、correct=null，不随意按输出顺序/高分/正确标签择优；结构上完全重复的预测条目由协议层拒绝，不回收其未经验证的分数。
- 合并/拆分/改写query导致锚点对不上，记span_unmatched、correct=null；不得因类型看起来相同就计正确。预测多余项记extra_unit、correct=false；gold缺少预测项记missing_unit、reported_confidence=null、effective_confidence=null、correct=false。错误和无法对齐都不计本次诊断通过，分别报告，不靠丢弃这些行提高指标。
- constraint/context本无分数；误把应处理请求标成非请求时，在同锚点对照中记错、分数保持null。无法唯一识别重复文本来源时记alignment_ambiguous，不编字符位置。
- 范围净化使语义失效：reported_confidence可保留内部已验证数字作观测，effective_confidence=null、correct=null、状态scope_invalidated；不进入校准。非法协议无法验证score则记protocol_unavailable，分数/逐项correct均null，整格仍失败；纯安全/范围终止只算对应整格结论，没有意图分数，不制造unit。
- 校准统计只使用唯一对齐、合法且未失效、分数非null的预测条目，报告其correct真假；必须同时报告上述missing_unit/extra_unit/span_unmatched/alignment_ambiguous/scope_invalidated/protocol_unavailable各固定状态数及全量覆盖分母。金标项/预测项计数分别报告，整格失败按case/round去重，不把漏项、多余项或多标签相加当失败格数。漏项无分数不参与数值分箱，但计端到端失败，不伪造0分或把它删出覆盖统计。

**本点执行策略固定observe_only**：不设0.8等拍脑袋阈值，不靠自报低分自动追问或把清楚的问题退回给用户；澄清仍由缺少必要信息的unclear语义触发。当前能先可靠落实的是“分数真实保存、能与实际对错比较”，不能在没有任何分数证据时声称置信度门禁有效。

后续启用数值决策前，需先冻结新样本/身份与评分定义，按case分离选择阈值的数据与验证数据（同题三次不能当三条独立样本），报告每个分段的样本数/正确率、高分错与低分对；证据不足就保留observe_only。政策需绑定模型/提示词/schema身份，不能跨版本沿用；是否自动追问/如何处理清楚但模型低分的问题是新增行为，要先写明并确认。该后续条目TD-505已采纳到M4阈值启用前；当前不追加模型调用预算。

## 7. 实施顺序与验证

1. 确认本简报与拟议Spec/design后，数据层先新增v8语义闭集、片段ID/条目契约和ToolSpec声明；旧v5/v6/v7校验不动，默认仍v5。
2. 新route_v8全文统一，不消费真实能力候选；同一次调用返回安全/范围/所有片段的语义条目，不加自由理由/推理。严格解析→硬校验→服务端结果类型匹配→既有计划执行，两loop共享相同规则。
3. TDD红→绿：工具元数据同源/权限即时变化、same-object异诉求/陌生对象、已授权证据不是能力询问、时间限定公开资料不是实时个人结果、明确的其他结果不误作知识或unclear、兜底结果不可被工具声明通配、原文片段遗漏/篡改/跨片段/同段多项/否定/引用、unclear逐项保留、混合引用、非法组合/故障不澄清、安全范围先终止；历史338格oracle及旧提示词回滚保持。
4. 分数观测：0/1/小数/非法/缺失边界、预测ID/gold ID/唯一锚点与wrong-label对齐、同片段多项/拆合/漏项/多余/重复/歧义/净化失效/非法协议各固定状态、null正确性与分数不伪造/覆盖分母保持、无原文/PII/自由理由；所有不同合法分数对当前执行结果等价，证明observe_only没有隐式阈值。历史TD-503不补分或重写。
5. 新业务链真实PG/Qdrant/TEI双租户文档异事实、混合明确内容+澄清、工具权限/审计/引用、服务故障partial，脚本化LLM只证明执行；受影响子集+Ruff/mypy/Bandit/alembic check，独立实施审查完整staged diff，B/M或实质变更才复审，一个功能点一个草稿PR/远端CI，不合并旧PR。
6. 本点离线通过不代表模型更准；后续真实验证另版本/身份/新问法/评分观测，保留旧60题及原预期作对照，不把失败原题复制入提示词；新调用计划在准备好后按用户已明确的TEMP规则执行授权流程，不询问余额或要求固定Key数量。当前仅准备方案，离线实施待本简报确认，不冒称新增真实预算已获批准。

## 8. 文档变更、取舍、回滚与确认边界

拟议Spec/design将新增显式v8语义→服务端映射与confidence observe_only，旧确认行为不静默改写。单点实施后同步handoff/README、review-log/台账/test-plan/milestone；当前仅方案准备，不写成已实现。

TD-504已采纳到M4默认启用前（方案待确认）；TD-505未校准分数不接自动阈值、模型/版本变化不沿用旧阈值，M4启用前单点验证。结构ID不保证同段语义完整→本点真实诊断复查；同种结果多工具的保守不可唯一匹配→扩工具前复查TD-504，当前不加动态选工具模型。历史指代/导航目标/安全续答/CI凭据问题沿TD-499/496/495/500，不同点混改。

回滚显式v8装配到v7/默认v5，ToolSpec新字段默认空且旧路径不消费；保留所有提示词/报告、旧分数未知不补，未引入表/迁移/工具权限。

需用户一次确认的实质变化：新v8模型协议、工具结果类型声明/程序映射、原文片段覆盖检查、诊断置信度观测（自动阈值仍关闭）；没有默认启用/合并/新真实预算授权。按AGENTS.md §11“AI护栏类功能，简报需用户确认后再编码”，此次不是重复确认旧v7或180次预算。

## 9. 独立方案复核与修正

首轮0 Blocker /2 Major /1 Minor，REQUEST CHANGES；未编码或调用模型。已修正：增加明确但不属于现有结果类型的other_clear_result合法出口，禁止工具声明该类型形成通配；文档内容类限定学校授权资料，明确其他任务不会被误归知识或unclear。分数对齐明确服务端预测ID/gold ID、独立于分类标签的唯一锚点、多项/漏项/多余项/拆合/歧义/净化失效/非法协议固定状态与correct可空规则，全量覆盖不因校准筛选缩分母。Minor为旧授权措辞，已机械改为当前仅准备方案。聚焦复核待结论。

最终聚焦设计复核：0 Blocker /0 Major /0 Minor PASS，首轮全部问题已修正。仅设计修正审查，未实施、不代表真实效果；只读无测试/联网/模型/.env。可供用户一次确认新方案，确认后按单点实施，无需重复确认既有澄清/示例需求。

## 10. 实施决策记录

- v8共用既有顶层安全/范围校验，entries取代模型intents；校验后仅由服务端生成兼容既有两loop的执行计划。新增内部语义条目/能力结果快照，不进入SSE或历史模型上下文；旧协议字段默认空，回滚oracle仅排除这些新增默认字段。
- 只有constraint/context时，不捏造待执行任务或澄清项；服务端标记context_only，以版本化固定“已收到你的说明，本次不执行操作。”收尾，零工具/答案调用。为兼容旧非空RouteResult仅生成内部固定回复槽位，不作为模型识别结果或分数统计项。
- 仅授权证据的fulfill仍走已授权知识证据链，不声称具备跨回合引用记忆；TD-499历史隔离保留，匹配工具不能创建证据白名单。
- 诊断对齐作为独立无网络模块接收已验证条目与版本化gold，按简报§6返回无原文闭集字段；本点以离线报告落盘检验，不新增真实诊断入口/预算或修改TD-503冻结文件。历史已冻结执行器测试使用测试内存身份验证mock行为，同时保留真实CLI检测漂移停止的断言。

## 11. 实施证据（2026-12-09）

- 新增`semantic_requests.py`（六字段entry严格校验、无损结构片段、真实工具声明快照与程序匹配）、`confidence_observation.py`（逐项分数/金标对齐与无原文报告投影）、`route_v8.md`和`request_context_v1.md`；修改contracts/chat_tools/router/prompt_loading/orchestrator/loop接通显式v8。ReAct无需另一份解析/工具匹配器，消费同一个服务端执行计划。
- 新测试`test_request_semantics_v8.py`/`test_confidence_observation.py`覆盖前述结构/语义组合/权限/无工具ID/未支持明确任务/纯约束/混合引用与observe_only；分数报告实际写临时JSON并读回，原文不会进入报告。旧oracle只排除新增默认空字段，历史接受集合/成功计划逐格保持。
- 历史TD-503诊断脚本未改，app哈希/文件集合变化后真实CLI应拒绝；对应测试显式验证这一点，模拟网络测试只用测试内存当下身份，不更新旧manifest/报告或旧授权。真实批次锁已存在的配置加载分支按设计skip，不把skip计通过，不读根.env或重放旧批次。
- 首轮受影响合并**465 passed /1 skipped /161.29s**（`.zcode/tmp/td504_affected.log`）；最终新增验证值提取/闭集报告语义投影及类型标注后**88 passed /18.65s**（`.zcode/tmp/td504_final_changes.log`），与465重叠，不相加。mypy app/tests **363文件**、Ruff app/tests/scripts/alembic全范围、Bandit app及最后受影响模块通过；alembic check无新迁移。
- 新真实业务`test_bs_m4_request_semantics_v8.py`：**1 passed /100.97s**，日志`.zcode/tmp/td504_business.log`。真实双租户PG/Qdrant/TEI上传审批/构建/发布，同问异事实/真实引用、混合明确项+澄清+只读操作、零工具纯澄清/明确不支持任务、服务故障partial/消息持久化/审计、ACL撤回后零命中与无泄漏。脚本LLM只证明执行链，不证明真实分类准确率。
- 首轮mypy仅发现新测试未收窄Optional route，已补断言；分数测试refactor未放宽生产协议。无真实模型调用、无临时配置/Key探测、无依赖/镜像升级；默认v5、旧v6/v7、历史报告/分数未知均保持。
- 文件清单：上述4新增生产资源、6既有实现文件（contracts/chat_tools/router/prompt_loading/orchestrator/loop）、2新unit测试/1新真实business、旧oracle测试与旧诊断测试的身份隔离适配、Spec/design/milestone/test-plan/tech-debt/review-log/README/handoff与本简报。无表/迁移；本点独立实施审查待执行。

## 12. 实施审查修正：保留当前背景和限制

首轮独立实施审查0B/1M/0m，REQUEST CHANGES：模型已返回的context/constraint被执行计划跳过，导致检索/生成丢“夜间器材借用”“只查某版”等必要信息。修复只在显式v8的服务端范围校验后，按原顺序收集本轮非request条目，经逐条来源/注入/租户/mixed允许片段复核，将这些背景/限制与获支持的knowledge/navigate query组成内部execution_query；两loop使用同一组合结果，原semantic entry与分数对齐锚点不改。

不能把原始整题回灌：只携合法非request背景/限制，不携已排除的操作/能力/不明确请求、危险或外租条目；固定兜底项不进入生成。若某个必要背景/限制未通过复核，不能悄悄丢弃后猜答案，当前请求全部改uncertain固定澄清，并失效对应分数。原文连续规则仍用于模型entry的query，内部执行query允许由已验证连续片段确定性组合，不宣称它是模型原句；完整背景只存在于同一回合，不恢复历史记忆或新增调用。

结构覆盖仍不保证语义/role正确。所有允许的当前背景/限制对本轮支持项保留，以免程序猜作用域；如语义矛盾或缺对象仍需模型按原规则unclear，不能用程序话题规则猜关系。新增快路径/ReAct实际search query与生成输入、mixed去除外租背景与未支持请求的断言；修后受影响测试/本点真实业务链及聚焦复审必须重跑，不重跑真实模型。

首轮聚焦复审仍发现1 Major：两次_scope_route将首次组合query再次当原文检查，后置背景或交错多项可能被误判为不可追溯，失效标记也可能对不上原entry。已改为**所有_scope_route仅核验原始语义/原始query并保留失效状态，最终_scope_route和输入护栏全部完成之后、分派loop前才由_execution_route组装执行query**。原文与执行形式不复用校验入口，失败失效集合始终用原entry query。补背景前置/后置/同轮交错多项的完整orchestrator快路径/ReAct、完整mixed流程及两次范围净化的分数失效断言；真实业务两路径改用背景后置，复测与聚焦复审待结论。

TD-504首轮独立实施审查0B/1M/0m，REQUEST CHANGES。Major为context/constraint已被理解但执行链丢掉，检索/生成可能答错对象/忽略版本限制。已修：范围复核后仅将合法本轮背景/限制与获支持请求组合为内部execution_query，两loop同源消费；不携已排除操作/能力/不明确/危险/外租内容，原语义/score锚点保持，不能安全保留背景时澄清并失效所有相关分数。

修后受影响114 passed/13.12s（`.zcode/tmp/td504_review_fix_tests.log`），增强本点真实业务1 passed/77.31s（`.zcode/tmp/td504_business_after_review.log`）：实际search query与答案模型两条路径保留当前背景/限制，引用/审计/持久化/双租户/ACL/故障断言仍通过，mixed排除内容不重入。mypy363、完整Ruff通过，最后不安全背景失效标记加断言后仅本文件复测结果另附；受影响Bandit复测。以上与原测试数重叠不相加，无真实模型调用或旧业务全量重跑；聚焦复审待结论。

TD-504第二轮Major修正复测：所有_scope_route保持原始query/entry，分派前_execution_route才一次组装，后置/交错背景不再误判来源或失效错分数。完整orchestrator快路径/ReAct前置/后置/交错多项、完整mixed净化去除不支持/外租内容、两次scope后真正失效score均覆盖；最终118 passed/11.87s（.zcode/tmp/td504_review_fix2_final.log），增强真实业务背景后置两路径1 passed/67.17s（.zcode/tmp/td504_business_after_review2.log），mypy363/Ruff全范围/受影响Bandit通过。mixed测试原安全片段缺本校独立归属而被既有guard正确拒绝，已改测试片段明确本校、不改安全门禁。旧测试数字均重叠不相加，真实模型0。聚焦复审待结论。

TD-504最终聚焦复审0 Blocker /0 Major /0 Minor PASS。此前背景丢失、组合query被再次当原文核验两个Major均关闭：原始query/entry与执行query分开，所有安全范围校验后只组合一次；后置/交错背景、完整mixed与失效score覆盖。118项/增强真实业务1项及静态日志已核对，复审只读，无重复测试/联网/模型/.env；此PASS不代表真实模型效果通过。最后语义测试文件36项/9.84s为前次增量，无需相加；最终118项/11.87s和业务1项/67.17s是最终审查修正证据。

TD-504交付身份：实现da4d543，草稿PR #157依赖未合并#156；backend48108688215/security48108699245按实现head启动，未完成不记通过。gitleaks8.24.3全历史本地扫描exit=0，零发现；本轮新起测试栈已清理，开发服务未操作。当前分支codex/td-504-request-plan-confidence，后续仅身份/状态文档回填不改backend源码/测试/锁，不重复本地或远端backend全量，最终文档head另做security。无PR合并授权/真实模型新调用。
