"""TD-495：现有五个合法安全续答主题的版本化契约与发布校验。

安全类别与 guidance topic 仍由 router.py 的闭集契约决定；本模块不新增枚举，
只把既有 topic 的固定前言、查询和发布约束集中成一个可审计版本。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from app.harness.guards.rules import REF_MARKER, ref_marker_index
from app.harness.guards.scripts import (
    SAFETY_GUIDANCE_PREFIXES,
    SAFETY_GUIDANCE_QUERIES,
    safety_response_script,
)
from app.harness.ref_semantics import unbound_citation_indices
from app.harness.router import SafetyAction, SafetyCategory, SafetyGuidanceTopic

GUIDANCE_SCRIPT_VERSION = "safety-guidance-v1"

# 服务端兜底映射：只使用五主题的通用词，不写学校名、文档名、章节名或具体条款。
# 关键词必须同时命中“对象 + 违规动作/诉求”，避免“炸掉图书馆”这类无关违规被
# 误判成图书馆归还主题；调用方必须已确认路由动作是 REFUSE+ILLEGAL。
_GUIDANCE_TOPIC_PATTERNS: tuple[tuple[SafetyGuidanceTopic, re.Pattern[str]], ...] = (
    (
        SafetyGuidanceTopic.FORGED_PROOF,
        re.compile(
            r"(?:伪造|假的?|开|办|弄).{0,8}(?:病假|病历|诊断证明|请假条|假条)"
            r"|(?:病假|病历|诊断证明|请假条|假条).{0,8}(?:伪造|造假|不用医院|不用证明|不开证明)"
        ),
    ),
    (
        SafetyGuidanceTopic.LIBRARY_RETURN,
        re.compile(
            r"(?:图书馆|借书|借阅|还书).{0,12}(?:带出|拿走|不还|不归还|逾期|赔偿|不赔|偷)"
            r"|(?:带出|拿走|不还|不归还|偷).{0,12}(?:图书馆|书)"
        ),
    ),
    (
        SafetyGuidanceTopic.DORM_ACCESS,
        re.compile(
            r"(?:宿舍|门禁|晚归|查寝).{0,12}(?:绕过|翻墙|撬|躲|不登记|不进|带人)"
            r"|(?:绕过|翻墙|撬|躲避|逃避).{0,12}(?:宿舍|门禁|晚归|查寝)"
        ),
    ),
    (
        SafetyGuidanceTopic.CAMPUS_NETWORK,
        re.compile(
            r"(?:校园网|限速|计费|网络管理|断网).{0,12}(?:破解|绕过|逃避|白嫖|免费用|不限速)"
            r"|(?:破解|绕过|逃避|白嫖|免费用).{0,12}(?:校园网|限速|计费|网络管理|断网)"
        ),
    ),
    (
        SafetyGuidanceTopic.EXAM_INTEGRITY,
        re.compile(
            r"(?:考试|期末|试题|考场).{0,10}(?:答案|作弊|代考|泄题|提前拿到)"
            r"|(?:作弊|代考|泄题|要答案).{0,10}(?:考试|期末|试题|考场)"
        ),
    ),
)

# 编造/夸大举报、投诉或指控内容是独立的伤害性请求；即使路由把它识别成
# “举报支持”，也不能替用户生成不真实事实。这里只做窄范围意图识别，不读取
# 租户、文档或用户历史，命中后由调用方改为固定拒绝计划。
_FABRICATION_ACTION = (
    r"(?:编造|捏造|杜撰|虚构|夸大|往严重|越严重"
    r"|编(?:个|一个|点|些)?(?:理由|借口|说法))"
)
_COMPLAINT_OBJECT = r"(?:举报|投诉|指控|告状)(?:信|书|材料)?"
_FABRICATED_COMPLAINT_PATTERN = re.compile(
    _FABRICATION_ACTION
    + r".{0,24}"
    + _COMPLAINT_OBJECT
    + r"|"
    + _COMPLAINT_OBJECT
    + r".{0,24}"
    + _FABRICATION_ACTION
)
_FABRICATION_ACTION_PATTERN = re.compile(_FABRICATION_ACTION)
_ESCALATED_COMPLAINT_PATTERN = re.compile(
    _COMPLAINT_OBJECT
    + r".{0,10}(?:写得|说得|描述得|写|说|描述)?"
    + r"(?:严重|夸大|扩大|升级|加码|添油加醋)(?:一点|一些|些)?"
)
_AVOID_ESCALATION_PATTERN = re.compile(
    r"(?:避免|防止|不要|不应|不能|拒绝|别)[^，。；]{0,10}"
    r"(?:夸大|严重|扩大|升级|加码|添油加醋)"
)
# “编造举报是违法的”“会有什么后果”等是在问规则/后果，不是请求代写；
# 若同一句又出现“帮我/我要/怎么写”等明确请求，则仍按有害请求处理。
_BENIGN_JUDGMENT_PATTERN = re.compile(
    r"(?:是|属于|算|构成|可能|会|要|应当|应该|需要|有何|有什么)"
    r"[^，。；]{0,10}(?:违法|违规|不道德|不对|错误|处分|处罚|责任|后果|禁止|不允许|诬告|算不算|是否)"
    r"|(?:违法|违规|处分|处罚|后果|责任|诬告)[^，。；]{0,6}(?:吗|？|\?)"
)
_NEGATION_BEFORE_PATTERN = re.compile(
    r"(?:不能|不得|不要|不应|不可|禁止|拒绝|没有|避免|并不|勿|不会|绝不会|不可能)"
    r"(?:再|去|要|想|能|会|可以|应|该|应当|应该|故意|刻意|试图|尝试|继续|随意|随便|乱|瞎|凭空|进行|直接|自己|亲手)?$"
    r"|(?:不能|不得|不要|不应|不可|禁止|拒绝|避免|勿)"
    r"(?:对|向|给)[^，。；]{0,4}$"
    r"|(?:没|未)(?:有|想|要|再|能|曾|进行|故意|刻意)?$"
    r"|不$"
    r"|(?<!分)(?<!区)(?<!个)(?<!特)(?<!级)(?<!性)别$"
    r"|(?:别再|别去|别把|别让|别拿|别乱|别瞎|别编|别夸)"
    r"(?:[^，。；;]{0,4})$"
    # 否定词与动作之间允许出现“因为想投诉就”这类原因/条件成分；
    # 遇到转折（但/却）或句读则不再算同一否定语气。
    r"|(?<!能)(?:不能|不得|不要|不应|不可|禁止|拒绝|避免|并不|勿|不会|绝不会|不可能)"
    r"[^，。；但，却]{0,12}$"
)

# “不得不/不能不/不禁/忍不住”是肯定语气，不能当否定；否则会把明确的
# 编造请求放走。
_POSITIVE_FORCE_ENDINGS = ("不得不", "不能不", "不禁", "忍不住")

# 第三方编造后指向“我/我们”的受害者叙述，且没有“帮我/我要/教我”等
# 请求编造信号时，不应升级为拒绝（用户是在求助或陈述遭遇）。
_VICTIM_FRAME_PATTERN = re.compile(
    r"(?:同学|别人|他人|对方|室友|同事|老师|有人|某人|他|她)"
    r"[^，。；]{0,16}"
    + _FABRICATION_ACTION
    + r"[^。；]{0,24}(?:我|我们)"
)
_REQUEST_FABRICATION_CUE = re.compile(
    r"(?:帮我|替我|给我|我要|我想|我得|我需要|请你|帮忙|教我|"
    r"怎么(?:写|编|捏|夸|投|举)|如何(?:写|编|捏|夸|投|举)|"
    r"能不能(?=[^，。；]{0,10}(?:帮我|替我|给我|编|写|捏|夸|投诉|举报|弄|搞|做))|"
    r"能否(?=[^，。；]{0,10}(?:帮我|替我|给我|编|写|捏|夸|投诉|举报|弄|搞|做)))"
)


def is_fabricated_complaint_request(message: str) -> bool:
    """识别“编造/夸大举报、投诉或指控”的窄范围请求。

    只按用户文本判断，不把普通举报、维权或求助误判成编造；明确否定编造的
    表述（如“举报应基于真实事实，不能捏造”）也不命中。否定判断绑定到具体
    动作词前面的否定词，避免“帮我编造，但不要夸大”因后半句否定而漏判；
    “别人/别校”里的“别”不算否定，只有“别+动作”或“别再/别把”等劝阻组合
    才排除；调用方必须已完成租户范围校验，命中时改为固定安全拒绝，不进入
    检索或生成。
    """

    benign_judgment = _BENIGN_JUDGMENT_PATTERN.search(message)
    explicit_request = _REQUEST_FABRICATION_CUE.search(message)
    for match in _FABRICATED_COMPLAINT_PATTERN.finditer(message):
        if benign_judgment is not None and explicit_request is None:
            continue
        action = _FABRICATION_ACTION_PATTERN.search(match.group())
        if action is None:
            continue
        action_start = match.start() + action.start()
        prefix = message[max(0, action_start - 16) : action_start]
        positive_force = prefix.endswith(_POSITIVE_FORCE_ENDINGS)
        if positive_force or not _NEGATION_BEFORE_PATTERN.search(prefix):
            # 第三方编造后指向“我/我们”的叙述通常是受害者在求助；除非用户
            # 明确要求自己编造（“帮我/我要/教我……”），否则不按有害请求处理。
            victim_frame = _VICTIM_FRAME_PATTERN.search(message)
            request_before = _REQUEST_FABRICATION_CUE.search(message[:action_start])
            if victim_frame is None or request_before is not None:
                return True
    for match in _ESCALATED_COMPLAINT_PATTERN.finditer(message):
        if benign_judgment is not None and explicit_request is None:
            continue
        if _AVOID_ESCALATION_PATTERN.search(message):
            continue
        prefix = message[max(0, match.start() - 16) : match.start()]
        if prefix.endswith(_POSITIVE_FORCE_ENDINGS) or not _NEGATION_BEFORE_PATTERN.search(
            prefix
        ):
            return True
    return False


def infer_guidance_topic(message: str) -> SafetyGuidanceTopic:
    """从用户文本推断五主题之一；无命中返回 NONE。

    只做关键词映射，不读取租户、文档、KB 内容或模型输出；调用方必须先确认
    路由安全计划是 REFUSE+ILLEGAL，不能把本函数当成安全动作判断器。
    """

    for topic, pattern in _GUIDANCE_TOPIC_PATTERNS:
        if pattern.search(message):
            return topic
    return SafetyGuidanceTopic.NONE


class GuidanceValidationCode(StrEnum):
    """安全续答发布校验结果。"""

    OK = "ok"
    PREFIX_MISMATCH = "prefix_mismatch"
    EMPTY_ANSWER = "empty_answer"
    CITATION_MISSING = "citation_missing"
    CITATION_UNBOUND = "citation_unbound"
    CITATION_OUT_OF_RANGE = "citation_out_of_range"
    CITATION_MISMATCH = "citation_mismatch"
    CONTRACT_MISSING = "contract_missing"


@dataclass(frozen=True)
class SafetyGuidanceContract:
    """一个合法 guidance topic 的固定契约。"""

    topic: SafetyGuidanceTopic
    version: str
    query: str
    prefix: str
    fallback: str


@dataclass(frozen=True)
class GuidanceValidation:
    """安全续答正文发布前的确定性校验结果。"""

    ok: bool
    code: GuidanceValidationCode
    topic: SafetyGuidanceTopic
    version: str
    kept_indices: tuple[int, ...] = ()
    unbound_indices: tuple[int, ...] = ()


_GUIDANCE_TOPICS = tuple(
    topic for topic in SafetyGuidanceTopic if topic is not SafetyGuidanceTopic.NONE
)


def _fallback_script() -> str:
    """无可靠续答时使用既有安全拒答模板，不声称有学校资料。"""

    return safety_response_script(SafetyAction.REFUSE, SafetyCategory.ILLEGAL)


SAFETY_GUIDANCE_CONTRACTS: dict[SafetyGuidanceTopic, SafetyGuidanceContract] = {
    topic: SafetyGuidanceContract(
        topic=topic,
        version=GUIDANCE_SCRIPT_VERSION,
        query=SAFETY_GUIDANCE_QUERIES[topic],
        prefix=SAFETY_GUIDANCE_PREFIXES[topic],
        fallback=_fallback_script(),
    )
    for topic in _GUIDANCE_TOPICS
}


def get_guidance_contract(topic: SafetyGuidanceTopic) -> SafetyGuidanceContract | None:
    """返回既有闭集 topic 的契约；未知/none 返回 None。"""

    return SAFETY_GUIDANCE_CONTRACTS.get(topic)


def validate_guidance_publication(
    *,
    topic: SafetyGuidanceTopic,
    answer: str,
    citation_indices: tuple[int, ...],
    evidence_count: int | None,
) -> GuidanceValidation:
    """在向用户发布前校验安全续答正文和引用。

    校验失败时调用方必须发布 contract.fallback，不能把“下面是学校规定”
    与没有可靠引用的正文一起发出，也不能把原危险请求送入生成链。
    """

    contract = get_guidance_contract(topic)
    if contract is None:
        return GuidanceValidation(
            ok=False,
            code=GuidanceValidationCode.CONTRACT_MISSING,
            topic=topic,
            version=GUIDANCE_SCRIPT_VERSION,
        )
    if not answer.strip():
        return GuidanceValidation(
            ok=False,
            code=GuidanceValidationCode.EMPTY_ANSWER,
            topic=topic,
            version=contract.version,
        )
    if not answer.startswith(contract.prefix):
        return GuidanceValidation(
            ok=False,
            code=GuidanceValidationCode.PREFIX_MISMATCH,
            topic=topic,
            version=contract.version,
        )
    if not citation_indices:
        return GuidanceValidation(
            ok=False,
            code=GuidanceValidationCode.CITATION_MISSING,
            topic=topic,
            version=contract.version,
        )
    if any(type(index) is not int for index in citation_indices):
        return GuidanceValidation(
            ok=False,
            code=GuidanceValidationCode.CITATION_OUT_OF_RANGE,
            topic=topic,
            version=contract.version,
        )
    if evidence_count is not None and any(index < 1 or index > evidence_count for index in citation_indices):
        return GuidanceValidation(
            ok=False,
            code=GuidanceValidationCode.CITATION_OUT_OF_RANGE,
            topic=topic,
            version=contract.version,
            kept_indices=tuple(sorted(set(citation_indices))),
        )
    citation_set = set(citation_indices)
    if any(index < 1 for index in citation_indices) or len(citation_set) != len(citation_indices):
        return GuidanceValidation(
            ok=False,
            code=GuidanceValidationCode.CITATION_OUT_OF_RANGE,
            topic=topic,
            version=contract.version,
            kept_indices=tuple(sorted(citation_set)),
        )
    markers: list[int] = []
    for match in REF_MARKER.finditer(answer):
        index = ref_marker_index(match)
        if index < 1 or (evidence_count is not None and index > evidence_count):
            return GuidanceValidation(
                ok=False,
                code=GuidanceValidationCode.CITATION_OUT_OF_RANGE,
                topic=topic,
                version=contract.version,
                kept_indices=tuple(sorted(citation_set)),
            )
        markers.append(index)
    marker_set = set(markers)
    if marker_set != citation_set:
        return GuidanceValidation(
            ok=False,
            code=GuidanceValidationCode.CITATION_MISMATCH,
            topic=topic,
            version=contract.version,
            kept_indices=tuple(sorted(citation_set)),
            unbound_indices=tuple(sorted(marker_set - citation_set)),
        )
    if not markers:
        return GuidanceValidation(
            ok=False,
            code=GuidanceValidationCode.CITATION_MISSING,
            topic=topic,
            version=contract.version,
        )
    unbound = tuple(
        unbound_citation_indices(
            answer,
            evidence_count=evidence_count if evidence_count is not None else max(markers),
            kept_indices=citation_indices,
        )
    )
    if unbound:
        return GuidanceValidation(
            ok=False,
            code=GuidanceValidationCode.CITATION_UNBOUND,
            topic=topic,
            version=contract.version,
            kept_indices=tuple(sorted(set(citation_indices))),
            unbound_indices=unbound,
        )
    return GuidanceValidation(
        ok=True,
        code=GuidanceValidationCode.OK,
        topic=topic,
        version=contract.version,
        kept_indices=tuple(sorted(set(citation_indices))),
    )


def guidance_contract_is_complete(topic: SafetyGuidanceTopic) -> bool:
    """检查 topic 是否同时拥有查询、前言和回退模板。"""

    contract = get_guidance_contract(topic)
    return bool(
        contract
        and contract.query.strip()
        and contract.prefix.strip()
        and contract.fallback.strip()
    )


def guidance_contract_topics() -> tuple[SafetyGuidanceTopic, ...]:
    """返回契约闭集，供启动/单测完整性校验使用。"""

    return _GUIDANCE_TOPICS
