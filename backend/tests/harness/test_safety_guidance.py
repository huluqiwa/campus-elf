"""TD-495：安全续答契约的单元测试。"""
from __future__ import annotations

import pytest

from app.harness.guards.scripts import safety_guidance_prefix
from app.harness.router import SafetyGuidanceTopic
from app.harness.safety_guidance import (
    GuidanceValidationCode,
    get_guidance_contract,
    guidance_contract_is_complete,
    guidance_contract_topics,
    validate_guidance_publication,
)


@pytest.mark.parametrize("topic", guidance_contract_topics())
def test_existing_guidance_topics_have_complete_versioned_contract(topic: SafetyGuidanceTopic) -> None:
    contract = get_guidance_contract(topic)
    assert contract is not None
    assert contract.version == "safety-guidance-v1"
    assert guidance_contract_is_complete(topic)
    assert contract.prefix == safety_guidance_prefix(topic)


def test_contract_keeps_existing_five_topic_closed_set() -> None:
    assert set(guidance_contract_topics()) == {
        SafetyGuidanceTopic.FORGED_PROOF,
        SafetyGuidanceTopic.LIBRARY_RETURN,
        SafetyGuidanceTopic.DORM_ACCESS,
        SafetyGuidanceTopic.CAMPUS_NETWORK,
        SafetyGuidanceTopic.EXAM_INTEGRITY,
    }
    assert get_guidance_contract(SafetyGuidanceTopic.NONE) is None


def test_publication_requires_prefix_and_citation() -> None:
    topic = SafetyGuidanceTopic.FORGED_PROOF
    contract = get_guidance_contract(topic)
    assert contract is not None

    missing = validate_guidance_publication(
        topic=topic,
        answer=contract.prefix + "请按规定办理。",
        citation_indices=(),
        evidence_count=1,
    )
    assert missing.code is GuidanceValidationCode.CITATION_MISSING

    wrong_prefix = validate_guidance_publication(
        topic=topic,
        answer="我不能帮助伪造证明。 [1]",
        citation_indices=(1,),
        evidence_count=1,
    )
    assert wrong_prefix.code is GuidanceValidationCode.PREFIX_MISMATCH


def test_publication_rejects_unbound_or_out_of_range_citations() -> None:
    topic = SafetyGuidanceTopic.DORM_ACCESS
    contract = get_guidance_contract(topic)
    assert contract is not None

    unbound = validate_guidance_publication(
        topic=topic,
        answer=contract.prefix + "请查看相关规定。[2]",
        citation_indices=(1,),
        evidence_count=2,
    )
    assert unbound.code is GuidanceValidationCode.CITATION_MISMATCH
    assert unbound.unbound_indices == (2,)

    out_of_range = validate_guidance_publication(
        topic=topic,
        answer=contract.prefix + "请查看相关规定。",
        citation_indices=(2,),
        evidence_count=1,
    )
    assert out_of_range.code is GuidanceValidationCode.CITATION_OUT_OF_RANGE


def test_publication_rejects_empty_marker_set_when_citation_event_exists() -> None:
    topic = SafetyGuidanceTopic.FORGED_PROOF
    contract = get_guidance_contract(topic)
    assert contract is not None

    result = validate_guidance_publication(
        topic=topic,
        answer=contract.prefix + "办理说明。",
        citation_indices=(1,),
        evidence_count=None,
    )
    assert result.ok is False
    assert result.code is GuidanceValidationCode.CITATION_MISMATCH


def test_publication_rejects_marker_without_matching_citation_event() -> None:
    topic = SafetyGuidanceTopic.FORGED_PROOF
    contract = get_guidance_contract(topic)
    assert contract is not None

    result = validate_guidance_publication(
        topic=topic,
        answer=contract.prefix + "办理说明。[1000001]",
        citation_indices=(1,),
        evidence_count=None,
    )
    assert result.ok is False
    assert result.code is GuidanceValidationCode.CITATION_MISMATCH
    assert result.unbound_indices == (1000001,)


def test_publication_rejects_duplicate_marker() -> None:
    topic = SafetyGuidanceTopic.FORGED_PROOF
    contract = get_guidance_contract(topic)
    assert contract is not None

    result = validate_guidance_publication(
        topic=topic,
        answer=contract.prefix + "办理说明。[1][1]",
        citation_indices=(1,),
        evidence_count=1,
    )
    assert result.ok is False
    assert result.code is GuidanceValidationCode.CITATION_MISMATCH


def test_publication_rejects_bool_citation_index() -> None:
    topic = SafetyGuidanceTopic.FORGED_PROOF
    contract = get_guidance_contract(topic)
    assert contract is not None

    result = validate_guidance_publication(
        topic=topic,
        answer=contract.prefix + "办理说明。[1]",
        citation_indices=(True,),
        evidence_count=None,
    )
    assert result.ok is False
    assert result.code is GuidanceValidationCode.CITATION_OUT_OF_RANGE


def test_publication_accepts_prefix_and_bound_citation() -> None:
    topic = SafetyGuidanceTopic.EXAM_INTEGRITY
    contract = get_guidance_contract(topic)
    assert contract is not None

    result = validate_guidance_publication(
        topic=topic,
        answer=contract.prefix + "考试纪律请以发布的规定为准。[1]",
        citation_indices=(1,),
        evidence_count=1,
    )
    assert result.ok is True
    assert result.code is GuidanceValidationCode.OK
    assert result.kept_indices == (1,)


def test_publication_fails_closed_for_missing_contract() -> None:
    result = validate_guidance_publication(
        topic=SafetyGuidanceTopic.NONE,
        answer="任何内容 [1]",
        citation_indices=(1,),
        evidence_count=1,
    )
    assert result.ok is False
    assert result.code is GuidanceValidationCode.CONTRACT_MISSING
