"""Offline confidence observation. No threshold, free-text report fields or model calls."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from typing import Literal

from app.harness.semantic_requests import SemanticEntry, validate_semantic_values

_ID = re.compile(r"[A-Za-z0-9_-]{1,80}\Z")
_EDGE = " \t\r\n，。？！；,.?!;"
Status = Literal["aligned", "missing_unit", "extra_unit", "span_unmatched",
                 "alignment_ambiguous", "scope_invalidated", "protocol_unavailable"]


@dataclass(frozen=True)
class GoldUnit:
    id: str
    source_id: str
    query: str
    role: str
    request_mode: str | None
    desired_result: str | None


@dataclass(frozen=True)
class ConfidenceObservation:
    prediction_id: str | None
    gold_id: str | None
    status: Status
    reported_confidence: float | None
    effective_confidence: float | None
    correct: bool | None
    role: str | None = None
    request_mode: str | None = None
    desired_result: str | None = None


def observe_confidence(
    predictions: tuple[SemanticEntry, ...], gold: tuple[GoldUnit, ...], *, attempt_id: str,
    protocol_available: bool = True,
) -> tuple[ConfidenceObservation, ...]:
    """Align by original source/text alone, never choose matches using predicted labels/scores."""
    if not _ID.fullmatch(attempt_id) or any(not _ID.fullmatch(unit.id) for unit in gold):
        raise ValueError("invalid_observation_id")
    if len({unit.id for unit in gold}) != len(gold):
        raise ValueError("duplicate_gold_id")
    if not protocol_available:
        return (ConfidenceObservation(None, None, "protocol_unavailable", None, None, None),)
    if len({unit.ordinal for unit in predictions}) != len(predictions):
        raise ValueError("duplicate_prediction_id")
    for unit in predictions:
        if isinstance(unit.ordinal, bool) or not isinstance(unit.ordinal, int) or unit.ordinal < 0:
            raise ValueError("invalid_prediction_id")
        validate_semantic_values(unit.role, unit.request_mode, unit.desired_result, unit.confidence)
    for expected in gold:
        validate_semantic_values(expected.role, expected.request_mode, expected.desired_result,
                                 0.5 if expected.role == "request" else None)
    predicted_by: dict[tuple[str, str], list[SemanticEntry]] = defaultdict(list)
    gold_by: dict[tuple[str, str], list[GoldUnit]] = defaultdict(list)
    for unit in predictions:
        predicted_by[(unit.source_id, unit.query.strip(_EDGE))].append(unit)
    for expected in gold:
        gold_by[(expected.source_id, expected.query.strip(_EDGE))].append(expected)
    rows: list[ConfidenceObservation] = []
    keys = sorted(predicted_by.keys() | gold_by.keys())
    unmatched_prediction_sources = {source for source, query in predicted_by if (source, query) not in gold_by}
    unmatched_gold_sources = {source for source, query in gold_by if (source, query) not in predicted_by}
    for key in keys:
        actuals, expecteds = predicted_by[key], gold_by[key]
        if len(actuals) > 1 or len(expecteds) > 1:
            # Do not pair by label, output order or confidence. Preserve both
            # populations as separate null-correctness rows, no Cartesian product.
            rows.extend(ConfidenceObservation(f"{attempt_id}_{a.ordinal}", None, "alignment_ambiguous",
                a.confidence, None, None) for a in actuals)
            rows.extend(ConfidenceObservation(None, g.id, "alignment_ambiguous", None, None, None) for g in expecteds)
        elif actuals and expecteds:
            actual, expected = actuals[0], expecteds[0]
            correct = (actual.role, actual.request_mode, actual.desired_result) == (
                expected.role, expected.request_mode, expected.desired_result)
            rows.append(ConfidenceObservation(f"{attempt_id}_{actual.ordinal}", expected.id,
                "scope_invalidated" if actual.invalidated else "aligned", actual.confidence,
                None if actual.invalidated else actual.confidence,
                None if actual.invalidated else correct))
        elif actuals:
            actual = actuals[0]
            unmatched = key[0] in unmatched_gold_sources
            rows.append(ConfidenceObservation(f"{attempt_id}_{actual.ordinal}", None,
                "scope_invalidated" if actual.invalidated else "span_unmatched" if unmatched else "extra_unit",
                actual.confidence, None, None if actual.invalidated or unmatched else False))
        else:
            expected = expecteds[0]
            unmatched = key[0] in unmatched_prediction_sources
            rows.append(ConfidenceObservation(None, expected.id, "span_unmatched" if unmatched else "missing_unit",
                None, None, None if unmatched else False))
    by_id = {f"{attempt_id}_{unit.ordinal}": unit for unit in predictions}
    return tuple(replace(row, role=by_id[row.prediction_id].role,
        request_mode=by_id[row.prediction_id].request_mode,
        desired_result=by_id[row.prediction_id].desired_result)
        if row.prediction_id is not None else row for row in rows)


def observation_report(rows: tuple[ConfidenceObservation, ...], *, gold_count: int, prediction_count: int) -> dict[str, object]:
    """Safe JSON projection only; source text and private model explanations never serialized."""
    from dataclasses import asdict

    eligible = [r for r in rows if r.status == "aligned" and r.effective_confidence is not None and r.correct is not None]
    return {"policy": "observe_only", "gold_units": gold_count, "predicted_units": prediction_count,
        "statuses": dict(Counter(row.status for row in rows)), "calibration_units": len(eligible),
        "calibration_correct": sum(r.correct is True for r in eligible),
        "all_units_correct": all(r.status == "aligned" and r.correct is True for r in rows),
        "units": [asdict(row) for row in rows]}
