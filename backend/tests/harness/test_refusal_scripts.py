"""普通拒答话术单测（M4-A12-REFUSAL / TD-368）。"""

from app.harness.refusal_scripts import NO_EVIDENCE_REFUSAL_TEXT


def test_no_evidence_refusal_is_concise_and_topic_independent() -> None:
    """TD-487：信息不足直说暂无，不主动添加渠道或建议。"""

    assert NO_EVIDENCE_REFUSAL_TEXT == "暂时没有这方面的信息。"


def test_no_evidence_refusal_does_not_claim_execution() -> None:
    """拒答话术不得出现伪造执行/承诺类字面。"""

    for banned in ("已提交", "已批准", "已发送", "已删除", "已预约", "已开通"):
        assert banned not in NO_EVIDENCE_REFUSAL_TEXT
