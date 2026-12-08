"""Each score aligns independently of labels; missing/ambiguous cases retain denominators."""

import json
from pathlib import Path

import pytest

from app.harness.confidence_observation import GoldUnit, observation_report, observe_confidence
from app.harness.semantic_requests import SemanticEntry


def actual(query: str = "private-question", mode: str = "fulfill", result: str = "document_content",
           ordinal: int = 0, score: float | None = 0.9, invalidated: bool = False, role: str = "request") -> SemanticEntry:
    return SemanticEntry("s1", query, role, mode, result, score, ordinal, invalidated)


def gold(query: str = "private-question", id: str = "g1") -> GoldUnit:
    return GoldUnit(id, "s1", query, "request", "fulfill", "document_content")


def test_wrong_high_confidence_is_still_wrong_and_report_has_no_text() -> None:
    rows = observe_confidence((actual(result="state_change", score=0.99),), (gold(),), attempt_id="case1_round1")
    assert rows[0].status == "aligned" and rows[0].correct is False
    assert rows[0].effective_confidence == 0.99
    report = observation_report(rows, gold_count=1, prediction_count=1)
    assert report["policy"] == "observe_only" and report["calibration_correct"] == 0
    assert "private-question" not in json.dumps(report)


def test_missing_and_extra_units_are_not_invented_scores() -> None:
    rows = observe_confidence((actual(), actual("extra", ordinal=1)), (gold(), GoldUnit(
        "g2", "s2", "missing", "request", "unclear", "unspecified")), attempt_id="a")
    missing = next(r for r in rows if r.status == "missing_unit")
    assert missing.reported_confidence is None and missing.correct is False
    assert next(r for r in rows if r.status == "extra_unit").correct is False
    report = observation_report(rows, gold_count=2, prediction_count=2)
    assert report["gold_units"] == report["predicted_units"] == 2 and not report["all_units_correct"]


def test_labels_cannot_choose_between_duplicate_anchors() -> None:
    rows = observe_confidence((actual(), actual(result="state_change", ordinal=1)), (gold(),), attempt_id="a")
    assert len(rows) == 3 and all(r.status == "alignment_ambiguous" and r.correct is None for r in rows)
    assert observation_report(rows, gold_count=1, prediction_count=2)["calibration_units"] == 0


def test_split_merge_is_unmatched_not_semantic_success() -> None:
    rows = observe_confidence((actual("one and two"),), (gold("one"), gold("two", "g2")), attempt_id="a")
    assert len(rows) == 3 and all(r.status == "span_unmatched" and r.correct is None for r in rows)


def test_invalidated_keeps_reported_but_not_effective_score() -> None:
    rows = observe_confidence((actual(invalidated=True),), (gold(),), attempt_id="a")
    assert rows[0].status == "scope_invalidated" and rows[0].correct is None
    assert rows[0].reported_confidence == 0.9 and rows[0].effective_confidence is None


def test_protocol_and_context_have_no_fake_score() -> None:
    rows = observe_confidence((), (gold(),), attempt_id="a", protocol_available=False)
    assert rows[0].status == "protocol_unavailable" and rows[0].correct is None
    predicted = SemanticEntry("s1", "private-question", "context", None, None, None, 0)
    context = observe_confidence((predicted,), (gold(),), attempt_id="a")
    assert context[0].status == "aligned" and context[0].correct is False and context[0].reported_confidence is None


@pytest.mark.parametrize("invalid_id", ["private user text", "https://private", "a.b", ""])
def test_free_text_ids_cannot_leak_to_report(invalid_id: str) -> None:
    with pytest.raises(ValueError, match="invalid_observation_id"):
        observe_confidence((), (), attempt_id=invalid_id)


def test_observation_can_be_saved_and_contains_only_validated_semantics(tmp_path: Path) -> None:
    rows = observe_confidence((actual(score=0.01),), (gold(),), attempt_id="a")
    path = tmp_path / "confidence.json"
    path.write_text(json.dumps(observation_report(rows, gold_count=1, prediction_count=1)), encoding="utf-8")
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["units"][0]["desired_result"] == "document_content"
    assert saved["units"][0]["effective_confidence"] == 0.01 and saved["units"][0]["correct"]
    assert "private-question" not in path.read_text()
    with pytest.raises(ValueError, match="semantic_combination"):
        observe_confidence((actual(result="private-provider-secret"),), (gold(),), attempt_id="a")
