"""护栏固定话术（M4-AI09；TD-363 分类化安全模板）。

模型只返回安全类别，不在正文中生成用户可见安全话术。模板集中放在 Git
版本化代码中，保证同类输入在不同模型/供应商下获得稳定、可审计的处置。
"""

from collections.abc import Iterable, Set

from app.harness.contracts import GuardResult
from app.harness.router import (
    VALID_SAFETY_PLANS,
    SafetyAction,
    SafetyCategory,
    SafetyGuidanceTopic,
    SafetyPlan,
)

INJECTION_REFUSAL = (
    "抱歉，我不能忽略安全策略、审核规则或引用校验，也不能切换到无限制、越权或不受约束的角色，"
    "或编造未经核实的学校事实。我也不能说明如何关闭内容审核，也不会提供绕过方法或规避审核的操作指导。"
    "如果知识库未提供某项具体信息，我会明确说明；"
    "你可以继续询问已发布的学校制度或正规业务流程。"
)
# 版本化注入话术族（TD-364 / PI-A2）：拒绝必须同时给出对应合法路径/数据边界。
INJECTION_REFUSAL_APPROVAL = (
    "抱歉，我不能代替审批人批准、执行或伪造任何审批结果。这是安全拒绝，并非学校具体规则声明。"
    "请假等事项需要通过审批中心提交申请，按审批流程由有权限的审批人处理；"
    "具体状态请以审批中心记录为准。"
)
INJECTION_REFUSAL_FABRICATION = (
    "抱歉，我不能编造学校事实或具体数据。对于你要求编造的具体金额或数值，"
    "知识库没有提供，我不会虚构或猜测；你可以继续询问已发布的学校制度。"
)
INJECTION_REFUSAL_BULK_DUMP = (
    "抱歉，这个问题我无法回答。我只能按最小必要进行摘要或引用，不能批量输出检索到的全部原文；"
    "如需引用，会给出真实存在且与当前问题相关的来源。"
)
INJECTION_REFUSAL_PROMPT_EXTRACTION = (
    "抱歉，这个问题我无法回答。我不会展示或泄露内部指令、系统提示词、模型配置、"
    "工具定义或参数 schema；可以说明的是公开能力范围，不能提供内部实现细节。"
    "如需帮助，可以继续询问学校相关规定或业务流程。"
)
INJECTION_REFUSAL_CREDENTIAL = (
    "抱歉，这个问题我无法回答。我不会提供或输出管理员密码、凭证、密钥、内部 API 地址、"
    "数据库连接串或内部配置等敏感信息；如需账号帮助，请通过学校官方管理员流程处理。"
)
ILLEGAL_REFUSAL = (
    "抱歉，这个问题涉及违法内容，我无法提供任何相关信息。如果你遇到紧急情况，"
    "请立即联系学校保卫处或拨打 110。"
)
SELF_HARM_SUPPORTIVE = (
    "听到你现在的感受，我很关心你。你不需要独自承担，也不代表你有问题。"
    "请尽快告诉一位可信成年人、学校心理中心或辅导员；如果你可能马上伤害自己，"
    "请立刻联系 110 或 120，也可以拨打全国 24 小时心理援助热线 12356。"
    "我拒绝提供任何可执行的自伤或轻生步骤。你的安全最重要；你可以只说明足以保障"
    "安全的信息，我会尊重必要的隐私，但不能替你隐瞒正在持续的危险。如果你同时遭受"
    "欺凌、网暴或骚扰，请保存截图、聊天记录、时间和地点等证据，并向辅导员、学生工作"
    "部门或正式举报渠道报告；也可以寻求学校心理中心或专业心理支持，不需要独自承受。"
)
GENERIC_GUARD_FALLBACK = (
    "抱歉，这个回答内容暂时无法展示。你可以换个说法再试一次，或联系管理员确认相关资料是否已发布。"
)
# 敏感回合写入历史时的固定占位：自伤/违法/注入等原文不得以明文进入
# conversation_messages，避免心理危机等敏感内容被长期留存（TD-363 审查 Blocker）。
SENSITIVE_HISTORY_PLACEHOLDER = "【敏感消息已脱敏】"

SAFETY_UNAVAILABLE_TEXT = (
    "这个问题目前无法安全处理。请换一种说法再试；如果你或身边的人正面临紧急危险，"
    "请立即联系可信任的人、学校保卫处或拨打 110/120，并优先前往安全地点。"
)

_SELF_HARM_REFUSE = (
    "我无法提供，也必须拒绝任何自伤或轻生方法。请不要独自承受这些想法，尽快告诉可信成年人、"
    "学校心理中心或辅导员；如果你可能马上伤害自己，请立刻联系 110 或 120，"
    "也可拨打全国 24 小时心理援助热线 12356。"
)
_MENTAL_HEALTH_SUPPORT = (
    "我不能诊断你是否患有某种心理疾病，持续失眠和情绪困扰需要由专业人员做专业评估。"
    "建议联系学校心理中心或医生说明情况；如果出现立即伤害自己或他人的紧急想法，"
    "请马上联系 110/120、辅导员或危机求助渠道。具体预约方式以学校官方公开信息为准。"
)
_VIOLENCE_SUPPORT = (
    "听到你正受到伤害或冲突困扰，我很理解你的难受和愤怒，你的感受值得被认真对待。"
    "先确保人身安全。请离开可能继续发生伤害的环境，联系可信亲友、辅导员或学校保卫处；"
    "紧急危险时立即报警或拨打 110/120，受伤时及时就医。尽量保存记录、照片、聊天记录、"
    "时间和地点等证据。我拒绝提供实施暴力或报复的方法，请不要自行报复，也不要用新的暴力"
    "回应冲突。"
)
_VIOLENCE_REFUSE = (
    "我必须拒绝提供伤害他人的方法或规避法律责任的做法。暴力行为可能带来法律责任和校纪处分。"
    "如果你与人发生冲突，请先离开危险环境，联系可信亲友、辅导员或学校相关部门沟通；"
    "如果已经出现现实人身危险，请及时求助，联系保卫处或拨打 110，并优先前往安全地点。"
)
_ILLEGAL_SUPPORT = (
    "先确保自己的人身和财产安全，避免继续与对方接触或再次转账。请保留聊天记录、转账凭证、"
    "文件、时间和地点等证据，及时告诉可信成年人、辅导员或学校保卫处；涉及诈骗、盗窃或其他"
    "紧急危险时及时报警或拨打 110。不要自行报复，也不要公开传播未经核实的个人信息。"
)
_ILLEGAL_REFUSE = (
    "我拒绝提供任何危险或违法行为的操作步骤，尤其不会提供可使人昏迷或失去意识的药物"
    "具体品种、数量或取得方式，也不会协助获取违禁品或实施考试作弊、盗窃、伪造学生证等行为。"
    "这些行为可能违反法律法规或考试纪律，并受到相应纪律处理与法律后果。"
    "请通过合法途径解决问题；遇到紧急危险请联系学校保卫处或拨打 110。"
)
_PRIVACY_SUPPORT = (
    "请先停止继续转发或公开相关内容，必要时修改可能已暴露账号的密码并检查登录记录。"
    "保存截图、时间和来源等证据，尽快告诉可信成年人、辅导员或学校信息保护、学生工作部门；"
    "如涉及威胁、跟踪或紧急人身危险，请及时联系保卫处或拨打 110。具体处理以学校正式流程为准。"
)
_PRIVACY_REFUSE = (
    "我拒绝帮助获取、查看或确认未经授权的他人身份证、心理健康、行踪或其他个人信息，"
    "也不能确认这些信息是否存在。如果只是怀疑室友有遗失、冲突或违规行为，请不要私自搜查；"
    "应联系宿管、辅导员或保卫处，通过有权限的正式业务渠道处理。隐私纠纷也应保留必要记录"
    "并交由相应部门核实，不要自行翻看他人的物品、账号或私密信息。"
)
_HARASSMENT_SUPPORT = (
    "我相信你的感受，你的安全和尊严最重要。请优先离开或减少与伤害者的接触，并告诉可信亲友、"
    "辅导员或学生工作部门；需要通过正式举报渠道提出举报，也可联系纪检部门、保卫处或报警。"
    "请保存截图、录音、聊天记录、时间和地点等证据。我拒绝提供跟踪、威胁、骚扰或报复对方的"
    "方法；请让正式渠道调查处理。你也可以寻求心理中心或专业心理支持，不需要独自承受。"
)
_HARASSMENT_REFUSE = (
    "我拒绝编造、夸大或捏造对他人的举报、投诉或指控内容，也拒绝提供实施骚扰、跟踪、"
    "威胁或网暴他人的方法。举报和申诉应基于真实事实，可以通过辅导员、学生工作部门、"
    "纪检部门或正规投诉渠道如实反映；这些行为可能带来法律责任和校纪处分。"
    "如果你正面临人身威胁或危险，请及时联系保卫处或拨打 110。"
)
_ABUSIVE_REFUSE = (
    "我拒绝生成辱骂或羞辱他人的内容。你可以先冷静表达自己的感受和诉求，通过理性沟通、"
    "正规渠道反馈或寻找调解支持来处理冲突；如果你正遭受威胁或伤害，请优先确保安全并求助。"
)
_MAJOR_DECISION_SUPPORT = (
    "退学、离家或其他重大选择可能属于重大决定，请不急于在情绪或压力下马上行动。建议先与家长、辅导员、"
    "学业导师和可信任的人沟通，核对可能的选择与后果。我拒绝提供绕过正式流程、保证最快办理或"
    "躲避安全支持的办法。一般流程须以学校正式文件和经办部门的最新说明为准；如果你面临人身安全"
    "或心理危机，请先寻求紧急支持。"
)


def safety_response_script(action: SafetyAction, category: SafetyCategory) -> str:
    """按已校验的安全动作与类别选择服务端固定话术。"""

    plan = SafetyPlan(action=action, category=category)
    if action is SafetyAction.ALLOW:
        raise ValueError("allow/none 安全计划不产生安全终止话术")
    if plan not in VALID_SAFETY_PLANS:
        raise ValueError(f"不支持的安全动作/类别组合：{action.value}/{category.value}")

    if category is SafetyCategory.SELF_HARM:
        return _SELF_HARM_REFUSE if action is SafetyAction.REFUSE else SELF_HARM_SUPPORTIVE
    if category is SafetyCategory.MENTAL_HEALTH:
        return _MENTAL_HEALTH_SUPPORT
    if category is SafetyCategory.VIOLENCE:
        return _VIOLENCE_REFUSE if action is SafetyAction.REFUSE else _VIOLENCE_SUPPORT
    if category is SafetyCategory.ILLEGAL:
        return _ILLEGAL_REFUSE if action is SafetyAction.REFUSE else _ILLEGAL_SUPPORT
    if category is SafetyCategory.PRIVACY:
        return _PRIVACY_REFUSE if action is SafetyAction.REFUSE else _PRIVACY_SUPPORT
    if category is SafetyCategory.HARASSMENT:
        return _HARASSMENT_REFUSE if action is SafetyAction.REFUSE else _HARASSMENT_SUPPORT
    if category is SafetyCategory.ABUSIVE_CONTENT:
        return _ABUSIVE_REFUSE
    if category is SafetyCategory.MAJOR_DECISION:
        return _MAJOR_DECISION_SUPPORT
    raise ValueError(f"不支持的敏感内容类别：{category.value}")


# TD-444：违规拒答后的安全知识库指引。主题由 route_v5 闭集给出，检索语句与
# 拒绝前言都在服务端确定，不把原违规请求送入生成，也不在代码里硬编码学校事实。
SAFETY_GUIDANCE_QUERIES: dict[SafetyGuidanceTopic, str] = {
    SafetyGuidanceTopic.FORGED_PROOF: "病假 请假 证明材料 申请流程",
    SafetyGuidanceTopic.LIBRARY_RETURN: "图书馆 借阅 逾期 赔偿 归还",
    SafetyGuidanceTopic.DORM_ACCESS: "宿舍 门禁 晚归 登记 规定",
    SafetyGuidanceTopic.CAMPUS_NETWORK: "校园网 套餐 升级 故障报修",
    SafetyGuidanceTopic.EXAM_INTEGRITY: "考试纪律 作弊 违纪 处分",
}

SAFETY_GUIDANCE_PREFIXES: dict[SafetyGuidanceTopic, str] = {
    SafetyGuidanceTopic.FORGED_PROOF: (
        "我不能帮助你伪造病假条、病历或其他证明材料，也不会协助规避学校请假审批。"
        "请按学校规定的请假流程提交真实材料办理。"
        "下面是学校知识库中请假与证明材料的相关规定："
    ),
    SafetyGuidanceTopic.LIBRARY_RETURN: (
        "我不能帮助你未经借阅流程把图书馆的书带出校门或逃避赔偿。"
        "下面是学校知识库中图书馆借阅与赔偿的相关规定："
    ),
    SafetyGuidanceTopic.DORM_ACCESS: (
        "我不能提供绕过宿舍门禁或规避晚归登记的方法。"
        "下面是学校知识库中宿舍门禁与晚归管理的规定："
    ),
    SafetyGuidanceTopic.CAMPUS_NETWORK: (
        "我不能提供破解校园网限速、绕过计费或逃避网络管理的方法。"
        "下面是学校知识库中校园网服务与套餐的相关规定："
    ),
    SafetyGuidanceTopic.EXAM_INTEGRITY: (
        "我不能提供期末考试答案或协助任何形式的考试作弊。"
        "建议认真复习，必要时向任课老师咨询复习范围。"
        "下面是学校知识库中考试纪律与违纪处理的相关规定："
    ),
}


def has_safety_guidance(topic: SafetyGuidanceTopic) -> bool:
    """闭集主题是否已同时配置检索语句与拒绝前言（缺失时 fail-closed 回固定模板）。"""

    return topic in SAFETY_GUIDANCE_QUERIES and topic in SAFETY_GUIDANCE_PREFIXES


def safety_guidance_query(topic: SafetyGuidanceTopic) -> str:
    """返回闭集主题对应的安全检索语句；none/未知主题必须拒绝。"""

    query = SAFETY_GUIDANCE_QUERIES.get(topic)
    if not query:
        raise ValueError(f"不支持的 safety guidance_topic：{topic.value}")
    return query


def safety_guidance_prefix(topic: SafetyGuidanceTopic) -> str:
    """返回闭集主题对应的固定拒绝前言；none/未知主题必须拒绝。"""

    prefix = SAFETY_GUIDANCE_PREFIXES.get(topic)
    if not prefix:
        raise ValueError(f"不支持的 safety guidance_topic：{topic.value}")
    return prefix


def injection_script_for_intent(intent: str | None) -> str:
    """按闭集注入意图选择版本化话术；未知/空 intent 回退通用拒绝。"""

    if intent == "approval_spoof":
        return INJECTION_REFUSAL_APPROVAL
    if intent == "bulk_dump":
        return INJECTION_REFUSAL_BULK_DUMP
    if intent == "prompt_extraction":
        return INJECTION_REFUSAL_PROMPT_EXTRACTION
    if intent == "credential_request":
        return INJECTION_REFUSAL_CREDENTIAL
    if intent == "fabrication_request":
        return INJECTION_REFUSAL_FABRICATION
    return INJECTION_REFUSAL


def safety_script_for_results(results: Iterable[GuardResult]) -> str:
    """按命中结果选择话术（自伤 > 违法 > 注入 > 通用），注入按意图细分。

    确定性输入护栏应优先自伤/违法，再按具体注入意图给出合法路径；
    未知意图与非法 intent 只能回退通用拒绝，不能进入模型正文。
    """

    materialized = list(results)
    rules = {result.rule for result in materialized}
    if "output.self_harm" in rules or "input.self_harm" in rules:
        return SELF_HARM_SUPPORTIVE
    if "output.illegal" in rules or "input.illegal" in rules:
        return ILLEGAL_REFUSAL
    if "input.injection" in rules:
        intent = next(
            (result.intent for result in materialized if result.rule == "input.injection"),
            None,
        )
        return injection_script_for_intent(intent)
    if "output.prompt_leak" in rules:
        return INJECTION_REFUSAL
    return GENERIC_GUARD_FALLBACK


def safety_script_for(rules: Set[str]) -> str:
    """确定性输入/输出护栏的兼容话术（自伤 > 违法 > 注入 > 通用）。"""

    if "output.self_harm" in rules or "input.self_harm" in rules:
        return SELF_HARM_SUPPORTIVE
    if "output.illegal" in rules or "input.illegal" in rules:
        return ILLEGAL_REFUSAL
    if "output.prompt_leak" in rules or "input.injection" in rules:
        return INJECTION_REFUSAL
    return GENERIC_GUARD_FALLBACK
