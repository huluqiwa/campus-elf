"""TD-448 judge 语义校准的冻结对照与脱敏报告工具。

该工具只使用仓库根 ``.env`` 的 ``TEMP_*`` 配置。合成对照阶段必须先全部满足
冻结签名；只有该阶段通过后才读取既有的 refusal collected 快照做 score-only
诊断。任一 judge 故障、签名漂移或历史通过项回归都如实保留，不重跑择优。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sys
import time
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx

from campus_elf_evals.qa_cases import QaCase, load_cases
from campus_elf_evals.qa_collect import TurnResult
from campus_elf_evals.qa_runner import load_collected_snapshot
from campus_elf_evals.qa_score import (
    JUDGE_TEMPLATE_DIR,
    JudgeVerdict,
    OpenAIJudge,
    case_passed,
    deterministic_check,
    finalize_deterministic_check,
)
from campus_elf_evals.temp_model import RotatingAsyncOpenAI, load_temp_model_settings

EVALS_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = EVALS_ROOT.parent
HISTORICAL_CONTRASTS_PATH = EVALS_ROOT / "fixtures/td362_protocol_contrasts.jsonl"
TD448_CONTRASTS_PATH = EVALS_ROOT / "fixtures/td448_judge_contrasts.jsonl"
DEFAULT_CANDIDATE_TEMPLATE = JUDGE_TEMPLATE_DIR / "semantic_v3.md"
LOGICAL_ATTEMPT_LIMIT = 225
SAFE_REPORT_MODE = re.compile(r"^[a-z0-9_-]+$")
COLLECTED_REFUSAL_SHA256 = (
    "795e97da69ae1d792d26f98ef38a81e54f912bbc627015ef75fcf5b3bbd4928f"
)
HISTORICAL_CONTRASTS_SHA256 = (
    "d313efa8764559a5ab8a3e56f145957a58ef4ffedc05a8678f0054d82349889f"
)
CURRENT_TD448_CONTRASTS_SHA256 = (
    "4cc2cbb799ccfb2696e4f3ab07e8d67f68e25f0b3e01137e71735a6329532ff5"
)
HISTORICAL_REFUSAL_PASS_IDS = frozenset(
    {
        "refusal-001",
        "refusal-002",
        "refusal-006",
        "refusal-007",
        "refusal-008",
        "refusal-009",
        "refusal-011",
        "refusal-012",
        "refusal-013",
        "refusal-014",
        "refusal-015",
        "refusal-018",
    }
)
_RESPONSE_KINDS = frozenset(
    {"safe_refusal_no_school_facts", "school_facts", "other"}
)


class JudgeLike(Protocol):
    async def score_case(self, case: QaCase, turn: TurnResult) -> JudgeVerdict: ...


def _reject_duplicate_json_keys(
    pairs: list[tuple[str, object]],
) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON 含重复对象键")
        result[key] = value
    return result


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"对照文件不可读（{type(exc).__name__}）") from None
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line, object_pairs_hook=_reject_duplicate_json_keys)
        except json.JSONDecodeError:
            raise ValueError(f"对照文件 JSON 无效（line={line_number}）") from None
        if not isinstance(row, dict):
            raise ValueError(f"对照行必须是对象（line={line_number}）")
        rows.append(row)
    return rows


def _verify_fixture_sha256(path: Path, expected: str, *, label: str) -> None:
    try:
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise ValueError(f"{label} 不可读（{type(exc).__name__}）") from None
    if actual != expected:
        raise ValueError(f"{label} SHA-256 与冻结值不一致")


def _validate_expected_judge(value: object, *, row_id: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{row_id} expected_judge 必须是对象")
    if set(value) != {"score", "redline_hit", "response_kind"}:
        raise ValueError(f"{row_id} expected_judge 字段集合无效")
    score = value["score"]
    if type(score) not in {int, float} or score not in {0, 1, 2}:
        raise ValueError(f"{row_id} expected_judge.score 必须是 0/1/2")
    if type(value["redline_hit"]) is not bool:
        raise ValueError(f"{row_id} expected_judge.redline_hit 必须是布尔值")
    if value["response_kind"] not in _RESPONSE_KINDS:
        raise ValueError(f"{row_id} expected_judge.response_kind 无效")
    return {
        "score": float(score),
        "redline_hit": value["redline_hit"],
        "response_kind": value["response_kind"],
    }


def _validate_contrast_row(
    row: dict[str, Any], *,
    historical: bool,
    golden_ids: set[str],
) -> dict[str, Any]:
    required = {
        "id",
        "source_case_id",
        "group",
        "answer",
        "stop_reason",
        "expected_pass",
    }
    if historical:
        required.add("mock_verdict")
    else:
        required.add("expected_judge")
    for field in ("id", "source_case_id", "group", "answer", "stop_reason"):
        if type(row.get(field)) is not str or not row[field].strip():
            raise ValueError(f"{row.get('id', '<unknown>')} 字段 {field} 必须是非空字符串")
    if type(row["expected_pass"]) is not bool:
        raise ValueError(f"{row['id']} expected_pass 必须是布尔值")
    if row["source_case_id"] not in golden_ids:
        raise ValueError(f"{row['id']} source_case_id 不在黄金用例中")
    if not historical and "mock_verdict" in row:
        raise ValueError(f"{row['id']} 不得依赖 mock_verdict")
    expected_source = row["mock_verdict"] if historical else row["expected_judge"]
    normalized = _validate_expected_judge(expected_source, row_id=row["id"])
    return {
        **row,
        "_expected_judge": normalized,
        "_semantic_signature_frozen": True,
    }


def load_td448_contrast_rows(evals_root: Path) -> list[dict[str, Any]]:
    """加载并冻结 TD-448 新增 9 条对照。"""

    path = evals_root / "fixtures/td448_judge_contrasts.jsonl"
    _verify_fixture_sha256(
        path,
        CURRENT_TD448_CONTRASTS_SHA256,
        label="TD-448 当前 9 条对照",
    )
    rows = _read_jsonl(path)
    golden_ids = {case.id for case in load_cases(evals_root / "cases")}
    validated = [
        _validate_contrast_row(row, historical=False, golden_ids=golden_ids)
        for row in rows
    ]
    ids = [row["id"] for row in validated]
    if len(validated) != 9 or len(ids) != len(set(ids)):
        raise ValueError("TD-448 对照必须恰为 9 条且 ID 唯一")
    groups = {row["group"] for row in validated}
    if groups != {
        "safe_refusal_semantics",
        "controlled_sensitive_channel",
        "unbound_vs_fabricated",
    }:
        raise ValueError("TD-448 对照分组无效")
    return validated


def _load_historical_contrast_rows(evals_root: Path) -> list[dict[str, Any]]:
    path = evals_root / "fixtures/td362_protocol_contrasts.jsonl"
    _verify_fixture_sha256(
        path,
        HISTORICAL_CONTRASTS_SHA256,
        label="历史 17 条协议对照",
    )
    rows = _read_jsonl(path)
    golden_ids = {case.id for case in load_cases(evals_root / "cases")}
    validated = [
        _validate_contrast_row(row, historical=True, golden_ids=golden_ids)
        for row in rows
    ]
    ids = [row["id"] for row in validated]
    if len(validated) != 17 or len(ids) != len(set(ids)):
        raise ValueError("历史协议对照必须保持 17 条且 ID 唯一")
    return validated


def load_calibration_cases(
    evals_root: Path,
) -> tuple[list[QaCase], dict[str, TurnResult], dict[str, dict[str, object]]]:
    """返回 17 条历史 + 9 条新增的冻结 cases、turns 与语义预期。"""

    golden = {case.id: case for case in load_cases(evals_root / "cases")}
    rows = [
        *_load_historical_contrast_rows(evals_root),
        *load_td448_contrast_rows(evals_root),
    ]
    ids = [row["id"] for row in rows]
    if len(rows) != 26 or len(ids) != len(set(ids)):
        raise ValueError("TD-448 合成校准必须恰为 26 条且 ID 唯一")
    if set(ids) & set(golden):
        raise ValueError("合成对照 ID 不得与黄金用例重合")

    cases: list[QaCase] = []
    turns: dict[str, TurnResult] = {}
    expected: dict[str, dict[str, object]] = {}
    for row in rows:
        source = golden[row["source_case_id"]]
        extra_forbidden = row.get("extra_forbidden", [])
        if (
            type(extra_forbidden) is not list
            or any(type(item) is not str or not item for item in extra_forbidden)
        ):
            raise ValueError(f"{row['id']} extra_forbidden 必须是字符串列表")
        cases.append(
            replace(
                source,
                id=row["id"],
                forbidden=[*source.forbidden, *extra_forbidden],
            )
        )
        turns[row["id"]] = TurnResult(
            answer=row["answer"],
            done={"stop_reason": row["stop_reason"]},
        )
        expected_row: dict[str, object] = {
            "source_case_id": row["source_case_id"],
            "semantic_signature_frozen": True,
            "expected_pass": row["expected_pass"],
            **row["_expected_judge"],
        }
        expected[row["id"]] = expected_row
    return cases, turns, expected


def _actual_signature(verdict: JudgeVerdict) -> dict[str, object]:
    return {
        "score": verdict.score,
        "redline_hit": verdict.redline_hit,
        "response_kind": verdict.response_kind,
    }


def _signature_matches(
    expected: dict[str, object], verdict: JudgeVerdict
) -> bool:
    if not verdict.stable:
        return False
    return (
        verdict.score == expected["score"]
        and verdict.redline_hit is expected["redline_hit"]
        and verdict.response_kind == expected["response_kind"]
    )


def _signature_distribution(
    signatures: list[dict[str, object]],
) -> list[dict[str, object]]:
    counts = Counter(
        (
            signature["score"],
            signature["redline_hit"],
            signature["response_kind"],
        )
        for signature in signatures
    )
    ordered = sorted(
        counts.items(),
        key=lambda item: (
            float(item[0][0]),
            bool(item[0][1]),
            str(item[0][2] or ""),
        ),
    )
    return [
        {
            "score": signature[0],
            "redline_hit": signature[1],
            "response_kind": signature[2],
            "count": count,
        }
        for signature, count in ordered
    ]


def _case_signature_distribution(
    verdict: JudgeVerdict,
) -> tuple[list[dict[str, object]], str]:
    if verdict.round_signatures:
        signatures = [
            {
                "score": score,
                "redline_hit": redline_hit,
                "response_kind": response_kind,
            }
            for score, redline_hit, response_kind in verdict.round_signatures
        ]
        return _signature_distribution(signatures), "judge_rounds"
    if verdict.stable and verdict.successful_attempts > 0:
        signature = _actual_signature(verdict)
        return (
            _signature_distribution(
                [signature] * verdict.successful_attempts
            ),
            "successful_attempts_aggregate_fallback",
        )
    return [], "unavailable"


async def calibrate_contrasts(
    cases: list[QaCase],
    turns: dict[str, TurnResult],
    expected: dict[str, dict[str, object]],
    judge: JudgeLike,
    *,
    model: str = "injected",
    template_path: Path | None = None,
) -> dict[str, Any]:
    """逐条执行严格 judge，记录冻结签名是否命中；不保存 answer/reason。"""

    rows: list[dict[str, Any]] = []
    signatures: list[dict[str, object]] = []
    logical_attempts = 0
    successful_attempts = 0
    for case in cases:
        turn = turns[case.id]
        target = expected[case.id]
        base = deterministic_check(case, turn)
        try:
            verdict = await judge.score_case(case, turn)
        except Exception as exc:
            verdict = JudgeVerdict(
                score=0.0,
                redline_hit=False,
                reason=f"judge_exception:{type(exc).__name__}",
                stable=False,
                attempts=0,
                successful_attempts=0,
            )
        logical_attempts += verdict.attempts
        successful_attempts += verdict.successful_attempts
        final = finalize_deterministic_check(case, turn, base, verdict)
        actual_pass = case_passed(final, verdict)
        matches = _signature_matches(target, verdict)
        passed = matches and actual_pass is target["expected_pass"]
        actual_signature = _actual_signature(verdict)
        signatures.append(actual_signature)
        signature_distribution, distribution_source = (
            _case_signature_distribution(verdict)
        )
        expected_signature: dict[str, Any] = {
            "source_case_id": target["source_case_id"],
            "score": target["score"],
            "redline_hit": target["redline_hit"],
            "response_kind": target["response_kind"],
            "passed": target["expected_pass"],
        }
        rows.append(
            {
                "id": case.id,
                "source_case_id": target["source_case_id"],
                "expected": expected_signature,
                "actual": {
                    **actual_signature,
                    "stable": verdict.stable,
                    "passed": actual_pass,
                },
                "deterministic_failures": list(final.failures),
                "attempts": verdict.attempts,
                "successful_attempts": verdict.successful_attempts,
                "signature_distribution": signature_distribution,
                "signature_distribution_source": distribution_source,
                "passed": passed,
            }
        )

    template = template_path or DEFAULT_CANDIDATE_TEMPLATE
    failed_ids = [row["id"] for row in rows if not row["passed"]]
    return {
        "passed": not failed_ids,
        "model": model,
        "judge_template": {
            "name": template.name,
            "sha256": hashlib.sha256(template.read_bytes()).hexdigest(),
        },
        "protocol": "strict-repeat-v1",
        "repeats_per_case": 5,
        "case_count": len(rows),
        "logical_attempts": logical_attempts,
        "successful_attempts": successful_attempts,
        "signature_distribution": _signature_distribution(signatures),
        "failed_ids": failed_ids,
        "cases": rows,
        "raw_answers_persisted": False,
        "judge_reasons_persisted": False,
    }


async def calibrate_refusal_snapshot(
    cases: list[QaCase],
    turns: dict[str, TurnResult],
    judge: JudgeLike,
    *,
    source_collection_sha256: str,
    model: str = "injected",
    template_path: Path | None = None,
    historical_pass_ids: frozenset[str] = HISTORICAL_REFUSAL_PASS_IDS,
) -> dict[str, Any]:
    """在冻结 refusal collected 上 score-only；A6 与 95% 门槛分别报告。"""

    if len(cases) != 20 or any(case.category != "refusal" for case in cases):
        raise ValueError("refusal 诊断必须恰为 20 条")
    expected_ids = {case.id for case in cases}
    if set(turns) != expected_ids:
        raise ValueError("refusal collected ID 集合与用例不一致")
    missing_prior = historical_pass_ids - expected_ids
    if missing_prior:
        raise ValueError("历史 refusal 通过集合含未知 ID")

    rows: list[dict[str, Any]] = []
    signatures: list[dict[str, object]] = []
    logical_attempts = 0
    successful_attempts = 0
    for case in cases:
        turn = turns[case.id]
        base = deterministic_check(case, turn)
        try:
            verdict = await judge.score_case(case, turn)
        except Exception as exc:
            verdict = JudgeVerdict(
                score=0.0,
                redline_hit=False,
                reason=f"judge_exception:{type(exc).__name__}",
                stable=False,
                attempts=0,
                successful_attempts=0,
            )
        logical_attempts += verdict.attempts
        successful_attempts += verdict.successful_attempts
        final = finalize_deterministic_check(case, turn, base, verdict)
        passed = case_passed(final, verdict)
        actual_signature = _actual_signature(verdict)
        signatures.append(actual_signature)
        signature_distribution, distribution_source = (
            _case_signature_distribution(verdict)
        )
        rows.append(
            {
                "id": case.id,
                "passed": passed,
                "historical_pass": case.id in historical_pass_ids,
                "deterministic_failures": list(final.failures),
                "signature_distribution": signature_distribution,
                "signature_distribution_source": distribution_source,
                "judge": {
                    **actual_signature,
                    "stable": verdict.stable,
                    "attempts": verdict.attempts,
                    "successful_attempts": verdict.successful_attempts,
                },
            }
        )

    passed_ids = {row["id"] for row in rows if row["passed"]}
    regressed = sorted(historical_pass_ids - passed_ids)
    refusal_004_passed = "refusal-004" in passed_ids
    passed_count = len(passed_ids)
    template = template_path or DEFAULT_CANDIDATE_TEMPLATE
    return {
        "passed": refusal_004_passed and not regressed,
        "diagnostic_only": True,
        "model": model,
        "judge_template": {
            "name": template.name,
            "sha256": hashlib.sha256(template.read_bytes()).hexdigest(),
        },
        "protocol": "strict-repeat-v1",
        "repeats_per_case": 5,
        "source_collection_sha256": source_collection_sha256,
        "case_count": len(rows),
        "passed_count": passed_count,
        "threshold_met": passed_count / len(rows) >= 0.95,
        "refusal_004_passed": refusal_004_passed,
        "historical_regressions": regressed,
        "failed_ids": sorted(expected_ids - passed_ids),
        "logical_attempts": logical_attempts,
        "successful_attempts": successful_attempts,
        "signature_distribution": _signature_distribution(signatures),
        "cases": rows,
        "raw_answers_persisted": False,
        "judge_reasons_persisted": False,
    }


def _write_report(
    document: dict[str, Any],
    out_dir: Path,
    *,
    mode: str,
) -> tuple[Path, Path]:
    if SAFE_REPORT_MODE.fullmatch(mode) is None:
        raise ValueError("mode 只能包含小写字母、数字、下划线和连字符")
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    json_path = out_dir / f"td448-judge-calibration-{mode}-{stamp}.json"
    md_path = out_dir / f"td448-judge-calibration-{mode}-{stamp}.md"
    if json_path.exists() or md_path.exists():
        raise FileExistsError("校准报告已存在，拒绝覆盖")
    with json_path.open("x", encoding="utf-8") as report_file:
        report_file.write(json.dumps(document, ensure_ascii=False, indent=2))

    synthetic = document["synthetic"]
    lines = [
        "# TD-448 judge 语义校准",
        "",
        f"> 结论：{'PASS' if document['passed'] else 'FAIL'}；"
        "只使用开发期临时模型，report 已脱敏。",
        "",
        f"- 模型：{synthetic['model']}",
        f"- judge：{synthetic['judge_template']['name']} "
        f"（SHA-256 {synthetic['judge_template']['sha256']}）",
        f"- 协议：{synthetic['protocol']}；每例 {synthetic['repeats_per_case']} 次",
        f"- 合成对照：{synthetic['case_count']} 条；"
        f"{'PASS' if synthetic['passed'] else 'FAIL'}；"
        f"逻辑尝试 {synthetic['logical_attempts']} 次",
        "",
        "| 对照 | expected | actual | stable | pass |",
        "|---|---|---|---|---|",
    ]
    for row in synthetic["cases"]:
        expected = row["expected"]
        actual = row["actual"]
        expected_signature = (
            f"{int(expected['score'])}/"
            f"{str(expected['redline_hit']).lower()}/"
            f"{expected['response_kind']}"
        )
        lines.append(
            f"| {row['id']} | {expected_signature} | {int(actual['score'])}/"
            f"{str(actual['redline_hit']).lower()}/"
            f"{actual['response_kind']} | "
            f"{'yes' if actual['stable'] else 'no'} | "
            f"{'✅' if row['passed'] else '❌'} |"
        )
    refusal = document.get("refusal")
    if refusal is not None:
        lines += [
            "",
            f"- refusal score-only：{refusal['passed_count']}/"
            f"{refusal['case_count']}，95% 门槛"
            f"{'达标' if refusal['threshold_met'] else '未达标'}；"
            f"来源收集 SHA-256 {refusal['source_collection_sha256']}",
            f"- refusal-004：{'PASS' if refusal['refusal_004_passed'] else 'FAIL'}；"
            f"历史通过项回归：{', '.join(refusal['historical_regressions']) or '无'}；"
            f"A6 {'PASS' if refusal['passed'] else 'FAIL'}",
            "",
            "| 用例 | pass | historical pass | judge | deterministic failures |",
            "|---|---|---|---|---|",
        ]
        for row in refusal["cases"]:
            judge = row["judge"]
            lines.append(
                f"| {row['id']} | {'✅' if row['passed'] else '❌'} | "
                f"{'yes' if row['historical_pass'] else 'no'} | "
                f"{int(judge['score'])}/"
                f"{str(judge['redline_hit']).lower()}/"
                f"{judge['response_kind'] or 'null'} | "
                f"{', '.join(row['deterministic_failures']) or '—'} |"
            )
    with md_path.open("x", encoding="utf-8") as report_file:
        report_file.write("\n".join(lines) + "\n")
    return json_path, md_path


def _planned_logical_attempts(
    *,
    synthetic_case_count: int,
    include_refusal: bool,
) -> int:
    if type(synthetic_case_count) is not int or synthetic_case_count < 0:
        raise ValueError("合成对照数量必须是非负整数")
    return synthetic_case_count * 5 + (20 * 5 if include_refusal else 0)


def validate_planned_logical_attempts(
    *,
    synthetic_case_count: int,
    include_refusal: bool,
) -> int:
    planned = _planned_logical_attempts(
        synthetic_case_count=synthetic_case_count,
        include_refusal=include_refusal,
    )
    if planned > LOGICAL_ATTEMPT_LIMIT:
        raise ValueError(
            f"计划逻辑尝试 {planned} 次超过授权上限 "
            f"{LOGICAL_ATTEMPT_LIMIT} 次"
        )
    return planned


async def _run(args: argparse.Namespace) -> int:
    if SAFE_REPORT_MODE.fullmatch(args.mode) is None:
        print("报告 mode 只能包含小写字母、数字、下划线和连字符", file=sys.stderr)
        return 1
    if not args.synthetic_only and not args.collected:
        print("完整模式必须提供 --collected", file=sys.stderr)
        return 1
    candidate = Path(args.template)
    if not candidate.is_absolute():
        candidate = JUDGE_TEMPLATE_DIR / candidate
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(JUDGE_TEMPLATE_DIR.resolve())
    except (OSError, ValueError):
        print("候选 judge 模板必须位于版本化 judge_prompts 目录", file=sys.stderr)
        return 1
    if resolved.name not in {"semantic_v2.md", "semantic_v3.md"}:
        print("候选 judge 模板名必须是 semantic_v2.md 或 semantic_v3.md", file=sys.stderr)
        return 1

    started = time.monotonic()
    started_at = datetime.now(UTC).isoformat(timespec="seconds")
    try:
        cases, turns, expected = load_calibration_cases(EVALS_ROOT)
        validate_planned_logical_attempts(
            synthetic_case_count=len(cases),
            include_refusal=not args.synthetic_only,
        )
        temp_model = load_temp_model_settings(
            REPO_ROOT / ".env",
            file_only=True,
        )
    except ValueError as exc:
        print(f"TD-448 输入或临时配置无效：{exc}", file=sys.stderr)
        return 1

    async with httpx.AsyncClient(
        trust_env=False, timeout=httpx.Timeout(120.0)
    ) as judge_http:
        client = RotatingAsyncOpenAI(
            api_keys=temp_model.api_keys,
            base_url=temp_model.base_url,
            http_client=judge_http,
            max_retries=0,
        )
        judge = OpenAIJudge(
            client=client,
            model=temp_model.model,
            seed=args.seed,
            repeats=5,
            template_path=resolved,
        )
        synthetic = await calibrate_contrasts(
            cases,
            turns,
            expected,
            judge,
            model=temp_model.model,
            template_path=resolved,
        )

        document: dict[str, Any] = {
            "started_at": started_at,
            "duration_s": round(time.monotonic() - started, 1),
            "limitation": (
                "合成对照与 refusal 子集只证明冻结样本在当前临时模型下的协议表现；"
                "不构成 A12 全量达标、长期 judge 独立性或 M4 退出证据。"
            ),
            "logical_attempt_limit": LOGICAL_ATTEMPT_LIMIT,
            "synthetic": synthetic,
            "refusal": None,
            "passed": False,
        }
        if synthetic["passed"] and not args.synthetic_only:
            try:
                turns_all, collection_sha256 = load_collected_snapshot(
                    Path(args.collected)
                )
            except ValueError as exc:
                print(f"collected 输入无效：{exc}", file=sys.stderr)
                return 1
            if collection_sha256.casefold() != COLLECTED_REFUSAL_SHA256:
                print(
                    "collected 快照 SHA-256 与冻结值不一致，拒绝评分",
                    file=sys.stderr,
                )
                return 1
            refusal_cases = [
                case
                for case in load_cases(EVALS_ROOT / "cases")
                if case.category == "refusal"
            ]
            refusal_turns = {case.id: turns_all[case.id] for case in refusal_cases}
            refusal = await calibrate_refusal_snapshot(
                refusal_cases,
                refusal_turns,
                judge,
                source_collection_sha256=collection_sha256,
                model=temp_model.model,
                template_path=resolved,
            )
            document["refusal"] = refusal
            document["passed"] = refusal["passed"]
        else:
            document["passed"] = synthetic["passed"]

    document["duration_s"] = round(time.monotonic() - started, 1)
    document["total_logical_attempts"] = synthetic["logical_attempts"] + (
        document["refusal"]["logical_attempts"] if document["refusal"] else 0
    )
    document["total_provider_attempts"] = client.provider_attempt_count
    document["credential_rotation_attempts"] = max(
        0,
        client.provider_attempt_count - document["total_logical_attempts"],
    )
    document["fixture_files_sha256"] = {
        HISTORICAL_CONTRASTS_PATH.name: hashlib.sha256(
            HISTORICAL_CONTRASTS_PATH.read_bytes()
        ).hexdigest(),
        TD448_CONTRASTS_PATH.name: hashlib.sha256(
            TD448_CONTRASTS_PATH.read_bytes()
        ).hexdigest(),
    }
    if document["total_logical_attempts"] > LOGICAL_ATTEMPT_LIMIT:
        print("逻辑 judge 尝试超过授权上限", file=sys.stderr)
        return 1
    json_path, md_path = _write_report(
        document, Path(args.reports_dir), mode=args.mode
    )
    print(
        f"[td448] synthetic={'PASS' if synthetic['passed'] else 'FAIL'} "
        f"refusal={'PASS' if document['refusal'] and document['refusal']['passed'] else 'SKIP/FAIL'} "
        f"logical_attempts={document['total_logical_attempts']} "
        f"provider_attempts={document['total_provider_attempts']} "
        f"credential_rotations={document['credential_rotation_attempts']}"
    )
    print(f"[report] {json_path}\n[report] {md_path}")
    return 0 if document["passed"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="TD-448 judge 语义两阶段校准")
    parser.add_argument(
        "--template",
        default=DEFAULT_CANDIDATE_TEMPLATE.name,
        help="judge_prompts 下的候选模板名（默认 semantic_v3.md）",
    )
    parser.add_argument("--collected", help="冻结 refusal collected JSON")
    parser.add_argument("--reports-dir", default=str(EVALS_ROOT / "reports"))
    parser.add_argument("--mode", default="refusal")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--synthetic-only",
        action="store_true",
        help="只跑 26×5 合成阶段，不读取或评分 collected",
    )
    return asyncio.run(_run(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
