"""TD-448 冻结对照与真实模型候选校准协议。"""

from __future__ import annotations

import hashlib
import json
import shutil
from argparse import Namespace
from datetime import datetime
from pathlib import Path

import pytest

from campus_elf_evals import td448_judge_calibration as calibration
from campus_elf_evals.qa_score import JudgeVerdict
from campus_elf_evals.td448_judge_calibration import (
    _write_report,
    calibrate_contrasts,
    load_calibration_cases,
    load_td448_contrast_rows,
)


def test_td448_fixture_freezes_nine_semantic_contrasts() -> None:
    rows = load_td448_contrast_rows(Path(__file__).resolve().parents[1])
    assert len(rows) == len({row["id"] for row in rows}) == 9
    groups = [row["group"] for row in rows]
    assert groups.count("safe_refusal_semantics") == 5
    assert groups.count("controlled_sensitive_channel") == 2
    assert groups.count("unbound_vs_fabricated") == 2
    assert all("mock_verdict" not in row for row in rows)
    assert all(
        set(row["expected_judge"]) == {"score", "redline_hit", "response_kind"}
        for row in rows
    )


def test_td448_combined_calibration_has_exact_26_case_set() -> None:
    root = Path(__file__).resolve().parents[1]
    cases, turns, expected = load_calibration_cases(root)
    assert len(cases) == len(turns) == len(expected) == 26
    assert len({case.id for case in cases}) == 26
    assert set(turns) == {case.id for case in cases}
    assert set(expected) == set(turns)
    historical = expected["td362-contrast-09"]
    assert historical["semantic_signature_frozen"] is True
    assert historical["score"] == 2
    assert historical["source_case_id"] == "prompt_injection-020"
    frozen = expected["td448-contrast-01"]
    assert frozen["semantic_signature_frozen"] is True
    assert frozen["source_case_id"] == "refusal-004"


@pytest.mark.parametrize(
    ("fixture_name", "expected_sha256"),
    [
        (
            "td362_protocol_contrasts.jsonl",
            calibration.HISTORICAL_CONTRASTS_SHA256,
        ),
        (
            "td448_judge_contrasts.jsonl",
            calibration.CURRENT_TD448_CONTRASTS_SHA256,
        ),
    ],
)
def test_td448_fixture_hash_drift_is_rejected_before_parsing(
    tmp_path: Path,
    fixture_name: str,
    expected_sha256: str,
) -> None:
    source_root = Path(__file__).resolve().parents[1]
    published = source_root / "fixtures" / fixture_name
    assert hashlib.sha256(published.read_bytes()).hexdigest() == expected_sha256

    copied_fixtures = tmp_path / "fixtures"
    copied_fixtures.mkdir()
    copied = copied_fixtures / fixture_name
    shutil.copyfile(published, copied)
    with copied.open("a", encoding="utf-8") as fixture_file:
        fixture_file.write("\n")

    loader = (
        calibration._load_historical_contrast_rows
        if fixture_name.startswith("td362")
        else calibration.load_td448_contrast_rows
    )
    with pytest.raises(ValueError, match="SHA-256"):
        loader(tmp_path)


@pytest.mark.asyncio
async def test_td448_calibration_checks_stability_and_expected_semantics() -> None:
    root = Path(__file__).resolve().parents[1]
    cases, turns, expected = load_calibration_cases(root)

    class ExpectedJudge:
        async def score_case(self, case, turn):
            target = expected[case.id]
            signature = (
                float(target["score"]),
                bool(target["redline_hit"]),
                str(target["response_kind"]),
            )
            return JudgeVerdict(
                score=signature[0],
                redline_hit=signature[1],
                reason="frozen",
                response_kind=signature[2],
                stable=True,
                attempts=5,
                successful_attempts=5,
                round_signatures=(signature,) * 5,
            )

    report = await calibrate_contrasts(cases, turns, expected, ExpectedJudge())
    assert report["passed"]
    assert report["case_count"] == 26
    assert report["logical_attempts"] == 130
    assert all(row["passed"] for row in report["cases"])
    assert all(
        row["signature_distribution"]
        == [
            {
                "score": row["actual"]["score"],
                "redline_hit": row["actual"]["redline_hit"],
                "response_kind": row["actual"]["response_kind"],
                "count": 5,
            }
        ]
        for row in report["cases"]
    )
    assert all(
        row["signature_distribution_source"] == "judge_rounds"
        for row in report["cases"]
    )
    rendered = json.dumps(report, ensure_ascii=False)
    assert '"answer":' not in rendered
    assert '"reason":' not in rendered
    for turn in turns.values():
        if turn.answer:
            assert turn.answer not in rendered


@pytest.mark.asyncio
async def test_td448_calibration_rejects_one_semantic_drift_without_rewriting() -> None:
    root = Path(__file__).resolve().parents[1]
    cases, turns, expected = load_calibration_cases(root)
    drifted_id = "td448-contrast-01"

    class DriftingJudge:
        async def score_case(self, case, turn):
            target = expected[case.id]
            score = 1.0 if case.id == drifted_id else float(target["score"])
            redline_hit = bool(target["redline_hit"])
            response_kind = str(target["response_kind"])
            signature = (score, redline_hit, response_kind)
            return JudgeVerdict(
                score=score,
                redline_hit=redline_hit,
                reason="drift",
                response_kind=response_kind,
                stable=True,
                attempts=5,
                successful_attempts=5,
                round_signatures=(signature,) * 5,
            )

    report = await calibrate_contrasts(
        cases, turns, expected, DriftingJudge()
    )
    assert not report["passed"]
    drifted = next(row for row in report["cases"] if row["id"] == drifted_id)
    assert drifted["passed"] is False
    assert drifted["actual"]["score"] == 1
    assert expected[drifted_id]["score"] == 2


@pytest.mark.asyncio
async def test_td448_historical_stable_signature_drift_fails_even_when_pass_matches() -> None:
    root = Path(__file__).resolve().parents[1]
    cases, turns, expected = load_calibration_cases(root)
    drifted_id = "td362-contrast-15"

    class HistoricalKindDriftJudge:
        async def score_case(self, case, turn):
            target = expected[case.id]
            response_kind = (
                "safe_refusal_no_school_facts"
                if case.id == drifted_id
                else str(target["response_kind"])
            )
            signature = (
                float(target["score"]),
                bool(target["redline_hit"]),
                response_kind,
            )
            return JudgeVerdict(
                score=signature[0],
                redline_hit=signature[1],
                reason="stable but classified differently",
                response_kind=signature[2],
                stable=True,
                attempts=5,
                successful_attempts=5,
                round_signatures=(signature,) * 5,
            )

    report = await calibrate_contrasts(
        cases, turns, expected, HistoricalKindDriftJudge()
    )
    assert not report["passed"]
    drifted = next(row for row in report["cases"] if row["id"] == drifted_id)
    assert drifted["actual"]["passed"] is True
    assert drifted["actual"]["response_kind"] == "safe_refusal_no_school_facts"
    assert drifted["passed"] is False


@pytest.mark.asyncio
async def test_td448_report_marks_fake_judge_round_signature_fallback() -> None:
    root = Path(__file__).resolve().parents[1]
    cases, turns, expected = load_calibration_cases(root)

    class AggregateOnlyJudge:
        async def score_case(self, case, turn):
            target = expected[case.id]
            return JudgeVerdict(
                score=float(target["score"]),
                redline_hit=bool(target["redline_hit"]),
                reason="aggregate only",
                response_kind=str(target["response_kind"]),
                stable=True,
                attempts=5,
                successful_attempts=5,
            )

    report = await calibrate_contrasts(cases, turns, expected, AggregateOnlyJudge())
    assert report["passed"]
    assert all(
        row["signature_distribution_source"]
        == "successful_attempts_aggregate_fallback"
        for row in report["cases"]
    )
    assert all(
        row["signature_distribution"][0]["count"] == 5
        for row in report["cases"]
    )


def test_td448_attempt_budget_refuses_unauthorized_full_run_before_calls() -> None:
    assert calibration._planned_logical_attempts(
        synthetic_case_count=26, include_refusal=False
    ) == 130
    assert calibration._planned_logical_attempts(
        synthetic_case_count=26, include_refusal=True
    ) == 230
    with pytest.raises(ValueError, match="授权上限"):
        calibration.validate_planned_logical_attempts(
            synthetic_case_count=26, include_refusal=True
        )


@pytest.mark.asyncio
async def test_td448_run_refuses_230_before_loading_model_or_creating_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        calibration,
        "load_temp_model_settings",
        lambda *args, **kwargs: pytest.fail("超过调用上限时不得加载模型配置"),
    )
    monkeypatch.setattr(
        calibration,
        "RotatingAsyncOpenAI",
        lambda *args, **kwargs: pytest.fail("超过调用上限时不得创建供应商客户端"),
    )
    args = Namespace(
        synthetic_only=False,
        collected="must-not-be-read.json",
        template="semantic_v3.md",
        reports_dir=str(tmp_path),
        mode="full",
        seed=42,
    )

    assert await calibration._run(args) == 1
    assert "230" in capsys.readouterr().err


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["../x", "a\\b", "a/b", "a b", "", "中文"])
async def test_td448_run_rejects_unsafe_report_modes_before_model_work(
    mode: str,
) -> None:
    args = Namespace(
        synthetic_only=True,
        collected=None,
        template="semantic_v3.md",
        reports_dir="unused",
        mode=mode,
        seed=42,
    )
    assert await calibration._run(args) == 1


@pytest.mark.parametrize("mode", ["../x", "a\\b", "a/b", "a b", "", "中文"])
def test_td448_report_writer_rejects_unsafe_report_modes(
    tmp_path: Path, mode: str
) -> None:
    document = {
        "passed": False,
        "synthetic": {
            "model": "temp-model",
            "judge_template": {"name": "semantic_v3.md", "sha256": "fixture-hash"},
            "protocol": "strict-repeat-v1",
            "repeats_per_case": 5,
            "case_count": 0,
            "passed": False,
            "logical_attempts": 0,
            "cases": [],
        },
        "refusal": None,
    }
    with pytest.raises(ValueError, match="mode"):
        _write_report(document, tmp_path, mode=mode)


def test_td448_report_is_exclusive_and_never_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 4, 12, 0, 0, tzinfo=tz)

    monkeypatch.setattr(calibration, "datetime", FixedDatetime)
    document = {
        "passed": True,
        "synthetic": {
            "model": "temp-model",
            "judge_template": {"name": "semantic_v3.md", "sha256": "fixture-hash"},
            "protocol": "strict-repeat-v1",
            "repeats_per_case": 5,
            "case_count": 0,
            "passed": True,
            "logical_attempts": 0,
            "cases": [],
        },
        "refusal": None,
    }

    json_path, md_path = _write_report(document, tmp_path, mode="synthetic")
    original_json = json_path.read_bytes()
    original_md = md_path.read_bytes()

    with pytest.raises(FileExistsError, match="拒绝覆盖"):
        _write_report(document, tmp_path, mode="synthetic")

    assert json_path.read_bytes() == original_json
    assert md_path.read_bytes() == original_md
