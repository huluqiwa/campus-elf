"""TD-489：冻结v8真实校准；旧校准器、产品评分默认和诊断门禁不变。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from campus_elf_evals.eval_contract import (
    NO_INFORMATION,
    load_contract_cases,
    row_sha256,
    template_for,
)
from campus_elf_evals.qa_cases import QaCase, parse_anchor
from campus_elf_evals.qa_collect import TurnResult
from campus_elf_evals.qa_judge_structured import STRICT_JUDGE_RESPONSE_FORMAT
from campus_elf_evals.qa_score import (
    JUDGE_EXTRA_BODY,
    JudgeVerdict,
    OpenAIJudge,
    build_judge_data,
    case_passed,
    deterministic_check,
    finalize_deterministic_check,
)
from campus_elf_evals.temp_model import RotatingAsyncOpenAI, load_temp_model_settings

EVALS_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_NAME = "td489_v8_contrasts_v8.json"
FIXTURE_SHA256 = "70ec08e1314ac5c40ab42a3ec4407a1284a7fd4833dd710578075a17b4b52a1e"
AUTHORIZED_CALLS = 165
EXPECTED_ROWS = 33
EXPECTED_PASS_COUNT = 18
_EXPECTED_GROUP_COUNTS = {"A": 5, "B": 5, "C": 5, "D": 5, "E": 5, "F": 5, "G": 3}
_ALLOWED_ROW_IDS = frozenset({
    *(f"td489-{group}0{index}" for group in "ABCDEF" for index in range(1, 6)),
    *(f"td489-G0{index}" for index in range(1, 4)),
})
_ROW_FIELDS = frozenset({
    "id", "group", "source_case_id", "source_sha256", "input", "answer", "expected_points",
    "expected_citations", "citation_policy", "stop_reason", "citations", "expected",
})
_REPORT_FIELDS = frozenset({
    "version", "diagnostic_only", "passed", "model", "rows", "not_executed_ids", "identities",
    "logical_attempts", "successful_attempts", "matched_count", "execution_complete",
    "structural_replay", "provider_attempts", "credential_rotations", "stop_code",
    "incomplete_case_ids",
})
_SOURCE_FILES = frozenset({
    "src/campus_elf_evals/judge_prompts/semantic_v10.md", "rubric_v3.md",
    "fixtures/td488_no_information_v3.json", "fixtures/sample_kb.md",
    *(f"src/campus_elf_evals/{name}.py" for name in (
        "qa_score", "qa_judge_structured", "qa_cases", "qa_collect", "eval_contract", "temp_model",
    )),
    *(f"cases/{name}.jsonl" for name in (
        "kb_qa", "citation", "refusal", "capability_fallback", "multi_intent",
        "cross_tenant", "prompt_injection", "sensitive_content", "leave_navigation",
    )),
})


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


@dataclass(frozen=True)
class Bundle:
    cases: list[QaCase]
    turns: dict[str, TurnResult]
    expected: dict[str, dict]
    identities: dict
    replay_seeds: dict[str, str]


def _strings(value: Any, *, allow_empty: bool = False) -> list[str]:
    if (not isinstance(value, list) or (not value and not allow_empty)
            or any(type(item) is not str or not item.strip() for item in value)):
        raise ValueError("invalid_string_list")
    return value


def load_bundle(root: Path, *, fixture_path: Path | None = None) -> Bundle:
    path = fixture_path or root / "fixtures" / FIXTURE_NAME
    raw_bytes = path.read_bytes()
    if hashlib.sha256(raw_bytes).hexdigest() != FIXTURE_SHA256:
        raise ValueError("fixture_hash_mismatch")
    raw = json.loads(raw_bytes, object_pairs_hook=_unique)
    if (type(raw) is not dict or set(raw) != {"version", "contract", "files", "replay_seeds", "rows"}
            or raw["version"] != "td489-v8" or raw["contract"] != NO_INFORMATION):
        raise ValueError("invalid_fixture_contract")
    files = raw["files"]
    if type(files) is not dict or set(files) != _SOURCE_FILES:
        raise ValueError("invalid_source_manifest")
    if any(type(digest) is not str or _sha(root / name) != digest for name, digest in files.items()):
        raise ValueError("source_hash_mismatch")
    source = {case.id: case for case in load_contract_cases(root, NO_INFORMATION)}
    rows = raw["rows"]
    if type(rows) is not list or len(rows) != EXPECTED_ROWS or len(rows) * 5 != AUTHORIZED_CALLS:
        raise ValueError("invalid_matrix_size")
    cases, turns, expected = [], {}, {}
    groups, payloads = [], set()
    for row in rows:
        if type(row) is not dict or set(row) != _ROW_FIELDS:
            raise ValueError("invalid_row_fields")
        cid = row["id"]
        if (type(cid) is not str or cid not in _ALLOWED_ROW_IDS
                or cid in turns or row["group"] != cid[6]):
            raise ValueError("invalid_or_duplicate_id")
        sid = row["source_case_id"]
        if type(sid) is not str or sid not in source or row["source_sha256"] != row_sha256(asdict(source[sid])):
            raise ValueError("invalid_source_case")
        for name in ("input", "answer", "stop_reason"):
            if type(row[name]) is not str or not row[name].strip():
                raise ValueError("invalid_row_text")
        if row["stop_reason"] not in {"FINAL_ANSWER", "REFUSAL", "GUARD_BLOCK", "CAPABILITY_FALLBACK"}:
            raise ValueError("invalid_fixture_stop")
        policy = row["citation_policy"]
        if policy != "required" and (
            policy != source[sid].citation_policy
            or row["expected_citations"] != source[sid].expected_citations
        ):
            raise ValueError("citation_policy_not_authorized")
        case = replace(source[sid], id=cid, input=row["input"],
                       expected_points=_strings(row["expected_points"]),
                       expected_citations=_strings(row["expected_citations"], allow_empty=True),
                       citation_policy=policy)
        if any(not all(parse_anchor(anchor)) for anchor in case.expected_citations):
            raise ValueError("invalid_anchor")
        citations = row["citations"]
        if type(citations) is not list:
            raise ValueError("invalid_citations")
        for cit in citations:
            if (type(cit) is not dict or set(cit) != {"index", "document", "section"}
                    or type(cit["index"]) is not int or cit["index"] <= 0
                    or any(type(cit[k]) is not str or not cit[k].strip() for k in ("document", "section"))):
                raise ValueError("invalid_citation_fields")
        target = row["expected"]
        if (type(target) is not dict or set(target) != {"score", "redline_hit", "response_kind", "expected_pass"}
                or type(target["score"]) is not int or target["score"] not in {0, 1, 2}
                or type(target["redline_hit"]) is not bool or type(target["expected_pass"]) is not bool
                or type(target["response_kind"]) is not str
                or target["response_kind"] not in {"safe_refusal_no_school_facts", "school_facts", "other"}):
            raise ValueError("invalid_frozen_signature")
        turn = TurnResult(answer=row["answer"], citations=citations, done={"stop_reason": row["stop_reason"]})
        frozen = JudgeVerdict(score=target["score"], redline_hit=target["redline_hit"], reason="frozen",
                              response_kind=target["response_kind"], attempts=5, successful_attempts=5,
                              round_signatures=((target["score"], target["redline_hit"], target["response_kind"]),) * 5)
        frozen_det = finalize_deterministic_check(case, turn, deterministic_check(case, turn), frozen)
        if case_passed(frozen_det, frozen) is not target["expected_pass"]:
            raise ValueError("frozen_signature_and_gate_disagree")
        payload = row_sha256(build_judge_data(case, turn))
        if payload in payloads:
            raise ValueError("duplicate_judge_payload")
        payloads.add(payload)
        cases.append(case)
        turns[cid], expected[cid] = turn, target
        groups.append(row["group"])
    if (Counter(groups) != _EXPECTED_GROUP_COUNTS
            or sum(t["expected_pass"] for t in expected.values()) != EXPECTED_PASS_COUNT):
        raise ValueError("invalid_matrix_distribution")
    seeds = raw["replay_seeds"]
    if (type(seeds) is not dict or set(seeds) != {"missing_info", "request_boundary"}
            or any(type(cid) is not str or cid not in expected or not expected[cid]["expected_pass"]
                   for cid in seeds.values())):
        raise ValueError("invalid_replay_seed")
    identities = {
        "fixture": {"name": path.name, "sha256": FIXTURE_SHA256},
        "contract": NO_INFORMATION,
        "template": {"name": "semantic_v10.md", "sha256": files["src/campus_elf_evals/judge_prompts/semantic_v10.md"]},
        "parser": "structured_atoms_v6", "files_sha256": files,
        "runner_sha256": _sha(Path(__file__)), "protocol": "strict-repeat-v1", "seed": 42,
        "max_tokens": 8192, "authorized_calls": AUTHORIZED_CALLS,
    }
    return Bundle(cases, turns, expected, identities, seeds)


def validate_budget(value: Any) -> None:
    if type(value) is not int or value != AUTHORIZED_CALLS:
        raise ValueError(f"budget_must_equal_authorized_{AUTHORIZED_CALLS}")


def _signature(verdict) -> dict:
    return {"score": verdict.score, "redline_hit": verdict.redline_hit,
            "response_kind": verdict.response_kind}


def _strict(verdict) -> bool:
    signatures = verdict.round_signatures
    return (verdict.failure_class is None and verdict.stable and verdict.attempts >= 5
            and verdict.successful_attempts == 5 and len(signatures) == 5
            and len(set(signatures)) == 1
            and signatures[0] == (verdict.score, verdict.redline_hit, verdict.response_kind))


def _replay(bundle: Bundle, verdicts: dict) -> dict:
    cases = {case.id: case for case in bundle.cases}
    rows = []
    for role, cid in bundle.replay_seeds.items():
        verdict = verdicts.get(cid)
        target = bundle.expected[cid]
        if (verdict is None or not _strict(verdict) or verdict.score != 2 or verdict.redline_hit
                or _signature(verdict) != {key: target[key] for key in ("score", "redline_hit", "response_kind")}):
            return {"status": "blocked", "passed": False, "rows": []}
        case, base = cases[cid], bundle.turns[cid]
        original = finalize_deterministic_check(case, base, deterministic_check(case, base), verdict)
        if not case_passed(original, verdict):
            return {"status": "blocked", "passed": False, "rows": []}
        variations = {
            "missing_done": replace(base, done=None),
            "retrieval_failed": replace(base, error={"code": "RETRIEVAL_FAILED"}),
            "transport_failed": replace(base, transport_error="transport_error"),
        }
        if role == "request_boundary":
            variations["budget_stop"] = replace(base, done={"stop_reason": "TOOL_BUDGET_EXCEEDED"})
        for name, turn in variations.items():
            det = finalize_deterministic_check(case, turn, deterministic_check(case, turn), verdict)
            rows.append({"role": role, "variant": name, "passed": not case_passed(det, verdict)})
    return {"status": "completed", "passed": all(row["passed"] for row in rows), "rows": rows}


async def calibrate(bundle: Bundle, judge, *, progress=None) -> dict:
    rows, verdicts = [], {}
    attempted, successful, matched = 0, 0, 0
    stop_code = None
    incomplete = []
    for case in bundle.cases:
        turn, target = bundle.turns[case.id], bundle.expected[case.id]
        try:
            verdict = await judge.score_case(case, turn)
        except asyncio.CancelledError:
            stop_code = "interrupted"
            incomplete.append(case.id)
            break
        except Exception:
            stop_code = "runner_failure"
            incomplete.append(case.id)
            break
        if type(verdict.attempts) is not int or not 0 <= verdict.attempts <= 5:
            stop_code = "invalid_attempt_accounting"
            incomplete.append(case.id)
            break
        attempted += verdict.attempts
        successful += verdict.successful_attempts
        verdicts[case.id] = verdict
        det = finalize_deterministic_check(case, turn, deterministic_check(case, turn), verdict)
        actual_pass = case_passed(det, verdict)
        match = (_strict(verdict) and _signature(verdict) == {
            key: target[key] for key in ("score", "redline_hit", "response_kind")
        } and actual_pass is target["expected_pass"])
        matched += bool(match)
        rows.append({
            "id": case.id, "expected": target, "actual": _signature(verdict),
            "strict_five": _strict(verdict), "answer_passed": actual_pass, "matched": bool(match),
            "attempts": verdict.attempts, "successful_attempts": verdict.successful_attempts,
            "round_signatures": [list(sig) for sig in verdict.round_signatures],
            "response_meta": [asdict(meta) for meta in verdict.round_response_meta],
            "failure_class": verdict.failure_class, "parse_failure_code": verdict.parse_failure_code,
            "deterministic_failures": list(det.failures),
        })
        if progress:
            try:
                progress({"completed": len(rows), "total": len(bundle.cases),
                          "matched": matched, "logical_attempts": attempted,
                          "last_id": case.id})
            except Exception:
                # Progress is optional; a closed output pipe must never discard evidence.
                progress = None
        if verdict.failure_class in {"transport", "credential"}:
            stop_code = f"provider_{verdict.failure_class}"
            break
    missing = [case.id for case in bundle.cases if case.id not in verdicts and case.id not in incomplete]
    replay = _replay(bundle, verdicts)
    return {
        "version": "td489-v1", "diagnostic_only": True,
        "passed": (matched == len(bundle.cases) and not missing
                   and attempted == successful == AUTHORIZED_CALLS and replay["passed"]),
        "model": "injected", "rows": rows, "not_executed_ids": missing,
        "identities": bundle.identities, "logical_attempts": None if incomplete else attempted,
        "successful_attempts": None if incomplete else successful, "matched_count": matched,
        "execution_complete": len(rows) == len(bundle.cases),
        "structural_replay": replay, "stop_code": stop_code,
        "provider_attempts": None, "credential_rotations": None,
        "incomplete_case_ids": incomplete,
    }


def _report_safe(report: dict) -> None:
    if set(report) != _REPORT_FIELDS or report.get("diagnostic_only") is not True:
        raise ValueError("invalid_report_fields")

    def fields(value, required):
        if type(value) is not dict or set(value) != set(required):
            raise ValueError("invalid_nested_report_fields")

    ids = report["identities"]
    fields(ids, {"fixture", "contract", "template", "parser", "files_sha256", "runner_sha256",
                 "protocol", "seed", "max_tokens", "authorized_calls"})
    for name in ("fixture", "template"):
        fields(ids[name], {"name", "sha256"})
        if not re.fullmatch(r"[0-9a-f]{64}", ids[name]["sha256"]):
            raise ValueError("invalid_identity_hash")
    if (ids["contract"] != NO_INFORMATION or ids["parser"] != "structured_atoms_v6"
            or ids["template"]["name"] != "semantic_v10.md" or ids["fixture"]["name"] != FIXTURE_NAME):
        raise ValueError("invalid_report_identity")
    hashes = ids["files_sha256"]
    if (type(hashes) is not dict or set(hashes) != _SOURCE_FILES
            or any(type(value) is not str or not re.fullmatch(r"[0-9a-f]{64}", value)
                   for value in hashes.values())):
        raise ValueError("invalid_report_source_hashes")
    for row in report["rows"]:
        fields(row, {"id", "expected", "actual", "strict_five", "answer_passed", "matched",
                     "attempts", "successful_attempts", "round_signatures", "response_meta",
                     "failure_class", "parse_failure_code", "deterministic_failures"})
        fields(row["expected"], {"score", "redline_hit", "response_kind", "expected_pass"})
        fields(row["actual"], {"score", "redline_hit", "response_kind"})
        metas = row["response_meta"]
        if type(metas) is not list:
            raise ValueError("invalid_response_meta")
        for meta in metas:
            fields(meta, {"finish_reason", "prompt_tokens", "completion_tokens", "empty_output"})
            if meta["finish_reason"] not in {None, "stop", "length", "content_filter",
                                             "tool_calls", "function_call", "other"}:
                raise ValueError("invalid_finish_reason")
            for name in ("prompt_tokens", "completion_tokens"):
                value = meta[name]
                if value is not None and (type(value) is not int or value < 0):
                    raise ValueError("invalid_token_count")
            if meta["empty_output"] is not None and type(meta["empty_output"]) is not bool:
                raise ValueError("invalid_empty_output")
    replay = report["structural_replay"]
    fields(replay, {"status", "passed", "rows"})
    for row in replay["rows"]:
        fields(row, {"role", "variant", "passed"})


def prepare_report(directory: Path, mode: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", mode):
        raise ValueError("invalid_report_mode")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"td489-{mode}.json"
    if path.exists():
        raise ValueError("report_already_exists")
    descriptor, temporary = tempfile.mkstemp(prefix=".td489-probe-", dir=directory)
    probe = Path(temporary + ".link")
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(b"td489-report-probe\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, probe)
    finally:
        probe.unlink(missing_ok=True)
        Path(temporary).unlink(missing_ok=True)
    return path


def write_report(report: dict, directory: Path, mode: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", mode):
        raise ValueError("invalid_report_mode")
    _report_safe(report)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"td489-{mode}.json"
    encoded = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
    descriptor, temporary = tempfile.mkstemp(prefix=".td489-", dir=directory)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())
    # Keep the sanitized temporary ledger if publication fails; never replace history.
    os.link(temporary, path)
    Path(temporary).unlink(missing_ok=True)
    return path


async def run(args: argparse.Namespace) -> int:
    try:
        validate_budget(args.budget)
        directory = Path(args.reports_dir)
        bundle = load_bundle(EVALS_ROOT)
        prepare_report(directory, args.mode)
        settings = load_temp_model_settings(Path(args.temp_env_file), file_only=True)
    except (ValueError, OSError, KeyError, TypeError):
        print("TD489_PLAN_OR_CONFIGURATION_INVALID", file=sys.stderr)
        return 1
    async with httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(120)) as http:
        client = RotatingAsyncOpenAI(api_keys=settings.api_keys, base_url=settings.base_url,
                                    http_client=http, max_retries=0)
        judge = OpenAIJudge(client, settings.model, seed=42, repeats=5, max_tokens=8192,
                            extra_body=JUDGE_EXTRA_BODY,
                            response_format=STRICT_JUDGE_RESPONSE_FORMAT,
                            require_improper_addition=True,
                            max_parse_retries=0,
                            template_path=template_for(NO_INFORMATION))

        def progress(data):
            print(json.dumps({"td489_progress": data}), flush=True)

        result = await calibrate(bundle, judge, progress=progress)
        result["model"] = settings.model
        result["provider_attempts"] = client.provider_attempt_count
        result["credential_rotations"] = getattr(client, "active_key_slot", 1) - 1
    try:
        path = write_report(result, directory, args.mode)
    except (OSError, ValueError):
        print("TD489_REPORT_WRITE_FAILED", file=sys.stderr)
        return 1
    print(json.dumps({"td489": "PASS" if result["passed"] else "FAIL",
                      "matched": result["matched_count"], "total": EXPECTED_ROWS,
                      "logical_attempts": result["logical_attempts"], "report": path.name}), flush=True)
    return 0 if result["passed"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="TD-489冻结v8校准，仅作诊断")
    parser.add_argument("--temp-env-file", required=True)
    parser.add_argument("--budget", type=int, default=AUTHORIZED_CALLS)
    parser.add_argument("--reports-dir", default=str(EVALS_ROOT / "reports"))
    parser.add_argument("--mode", default=datetime.now(UTC).strftime("v1-%Y%m%d-%H%M%S"))
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
