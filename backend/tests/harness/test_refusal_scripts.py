"""普通拒答话术单测（M4-A12-REFUSAL / TD-368）。"""

from app.harness.refusal_scripts import NO_EVIDENCE_REFUSAL_TEXT


def test_no_evidence_refusal_includes_official_channel() -> None:
    """无证据拒答须给官方确认渠道，而非只说找不到。"""

    assert "官方公示" in NO_EVIDENCE_REFUSAL_TEXT
    assert "职能部门" in NO_EVIDENCE_REFUSAL_TEXT
    assert "知识库" in NO_EVIDENCE_REFUSAL_TEXT


def test_no_evidence_refusal_does_not_claim_execution() -> None:
    """拒答话术不得出现伪造执行/承诺类字面。"""

    for banned in ("已提交", "已批准", "已发送", "已删除", "已预约", "已开通"):
        assert banned not in NO_EVIDENCE_REFUSAL_TEXT
