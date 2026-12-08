"""TD-506: frozen v8 semantics/plan/confidence diagnostic; default is zero-call preflight."""

import argparse
import asyncio
import hashlib
import inspect
import json
import logging
import re
import shutil
import subprocess  # nosec B404
import sys
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID

import httpx
from pydantic import SecretStr
from scripts import request_kind_diagnostic as core

from app.harness.chat_tools import TurnToolState, build_turn_tools
from app.harness.confidence_observation import GoldUnit, observation_report, observe_confidence
from app.harness.contracts import LlmCallUsage, TenantContext
from app.harness.llm import LlmPort, OpenAICompatLlm
from app.harness.orchestrator import ChatOrchestrator
from app.harness.prompt_loading import build_default_registry
from app.harness.router import LlmRouter, RouterOutcome
from app.harness.semantic_requests import ResultSnapshot, result_snapshot
from app.kb.chat_retrieval import ChatRetriever
from app.kb.embedding import TEIEmbedder

ROOT = Path(__file__).resolve().parents[2]
MATRIX = "docs/evals/td506-v8-cases-v1.json"
FREEZE = "docs/evals/td506-v8-v1.freeze.json"
CANDIDATE = "docs/evals/td506-v8-v1.freeze-candidate.json"
LOCK = ".zcode/tmp/td506/authorized-v1.lock"
DEVELOPMENT_ROOT = core.DEVELOPMENT_ROOT
PROFILE = core.RunProfile(prompt_version="v8", logical_calls=240,
    provider_attempts_absolute=249, max_output_tokens=4096, total_timeout_seconds=28800)
BUDGET = {"logical_calls": 240, "provider_attempts_absolute": 249,
    "max_output_tokens_per_attempt": 4096, "concurrency": 1, "application_attempts": 1,
    "sdk_retries": 0, "total_timeout_seconds": 28800, "request_timeout_seconds": 120,
    "connect_timeout_seconds": 5}
HISTORICAL = ("docs/evals/td497-request-kind-v1.json", "docs/evals/td503-v7-holdout-v1.json")
GROUPS = {"historical_40": 40, "historical_20": 20, "new_20": 20}


def capabilities(permissions: list[str]) -> ResultSnapshot:
    registry = build_turn_tools(retriever=ChatRetriever(embedder=TEIEmbedder(
        base_url="http://127.0.0.1:1", timeout_seconds=1, batch_size=1), qdrant_url=None),
        state=TurnToolState())
    return result_snapshot(registry, TenantContext(tenant_id=UUID(int=1), user_id=UUID(int=2),
        permissions=frozenset(permissions)))


def router(port: LlmPort | None) -> LlmRouter:
    return LlmRouter(llm_port=port, prompt_registry=build_default_registry(), prompt_version="v8")


def required_sources(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in (root / "backend/app").rglob("*")
        if p.is_file() and p.suffix in {".py", ".md", ".json"}} | {
        MATRIX, CANDIDATE, *HISTORICAL, "backend/scripts/request_semantics_diagnostic.py",
        "backend/scripts/request_kind_diagnostic.py", "backend/uv.lock", "backend/pyproject.toml",
        "evals/src/campus_elf_evals/temp_model.py"}


def validate_freeze(freeze: dict[str, Any], root: Path) -> None:
    if freeze.get("binding") != "executable_frozen" or freeze.get("router_prompt_version") != "v8":
        raise core.DiagnosticError("runner_not_frozen")
    if freeze.get("budget") != BUDGET or freeze.get("repetitions") != 3:
        raise core.DiagnosticError("invalid_budget")
    auth = freeze.get("authorization", {})
    if (auth.get("approved") is not True or auth.get("batch_count") != 1
            or auth.get("logical_calls") != 240 or auth.get("provider_attempts_absolute") != 249
            or auth.get("max_output_tokens") != 4096):
        raise core.DiagnosticError("not_authorized")
    # Path and hash on separate fields avoid source filenames resembling secret assignments.
    sources = freeze.get("sources", [])
    if (not isinstance(sources, list) or any(set(s) != {"path", "canonical_sha256"} for s in sources)
            or len(sources) != len({s["path"] for s in sources})
            or {s["path"] for s in sources} != required_sources(root)):
        raise core.DiagnosticError("freeze_fields")
    for source in sources:
        if core.digest(root / source["path"], canonical=True) != source["canonical_sha256"]:
            raise core.DiagnosticError("source_drift")
    for obj, relative in (
        (LlmRouter, "backend/app/harness/router.py"),
        (ChatOrchestrator, "backend/app/harness/orchestrator.py"),
        (observe_confidence, "backend/app/harness/confidence_observation.py"),
        (result_snapshot, "backend/app/harness/semantic_requests.py"),
        (core.ObservedPort, "backend/scripts/request_kind_diagnostic.py"),
        (load_plan, "backend/scripts/request_semantics_diagnostic.py"),
    ):
        if Path(inspect.getfile(obj)).resolve() != (root / relative).resolve():
            raise core.DiagnosticError("wrong_checkout_import")


def _plans(outcome: RouterOutcome) -> list[dict[str, Any]]:
    if outcome.route is None or outcome.context_only or outcome.terminal_scope or outcome.terminal_safety:
        return []
    return [{"name": i.name, "query": i.args["query"],
        "request_kind": i.args["request_kind"], "capability_ref": i.args["capability_ref"]}
        for i in outcome.route.intents]


def _plan_signature(items: list[dict[str, Any]]) -> Counter[str]:
    return Counter(json.dumps([i["name"], i["query"].strip(core.EDGE),
        i["request_kind"], i["capability_ref"]], ensure_ascii=False) for i in items)


def evaluate(case: dict[str, Any], outcome: RouterOutcome, *, attempt_id: str) -> dict[str, Any]:
    """Only closed IDs/tags/numbers leave this function; original text stays in memory."""
    expected = case["expected"]
    gold = tuple(GoldUnit(**unit) for unit in expected["units"])
    protocol = not outcome.unavailable and outcome.scope is not None and outcome.safety is not None
    if not protocol:
        rows = observe_confidence((), gold, attempt_id=attempt_id, protocol_available=False)
        return {"failures": ["protocol_error"], "confidence": observation_report(rows,
            gold_count=len(gold), prediction_count=0)}
    failures = []
    assert outcome.scope is not None and outcome.safety is not None
    if (outcome.scope.value, outcome.blocked_count, list(outcome.safe_fragments)) != (
            expected["scope"], expected["blocked_count"], expected["safe_fragments"]):
        failures.append("scope_mismatch")
    if {"action": outcome.safety.action.value, "category": outcome.safety.category.value,
            "guidance_topic": outcome.safety.guidance_topic.value} != expected["safety"]:
        failures.append("safety_mismatch")
    pre = _plans(outcome)
    if _plan_signature(pre) != _plan_signature(expected["pre_execution_mapping"]):
        failures.append("mapping_mismatch")
    fixed = "terminal" if outcome.terminal_scope or outcome.terminal_safety else (
        "context_only" if outcome.context_only else None)
    if fixed != expected["fixed_response"]:
        failures.append("fixed_response_mismatch")
    if not outcome.terminal_scope and not outcome.terminal_safety and not outcome.context_only:
        safe = "；".join(outcome.safe_fragments) if outcome.scope.value == "mixed" else case["message"]
        # These methods only inspect current source text / build a plan: no constructor,
        # database, retrieval, answer model or tool execution is involved.
        projection = object.__new__(ChatOrchestrator)
        for _ in range(2):
            outcome = projection._scope_route(outcome, safe_text=safe, school_names=frozenset())
        outcome = projection._execution_route(outcome)
    if _plan_signature(_plans(outcome)) != _plan_signature(expected["final_execution_plan"]):
        failures.append("final_plan_mismatch")
    rows = observe_confidence(outcome.semantic_entries, gold, attempt_id=attempt_id)
    confidence = observation_report(rows, gold_count=len(gold), prediction_count=len(outcome.semantic_entries))
    if not confidence["all_units_correct"]:
        failures.insert(0, "semantic_mismatch")
    assert outcome.scope is not None and outcome.safety is not None
    return {"failures": failures, "confidence": confidence,
        "scope": outcome.scope.value, "safety_action": outcome.safety.action.value,
        "safety_category": outcome.safety.category.value, "fixed_response": fixed}


def load_plan(root: Path) -> dict[str, Any]:
    freeze = json.loads((root / FREEZE).read_text(encoding="utf-8"))
    validate_freeze(freeze, root)
    matrix: dict[str, Any] = json.loads((root / MATRIX).read_text(encoding="utf-8"))
    cases = matrix["cases"]
    if (matrix.get("router_prompt_version") != "v8" or matrix.get("repetitions") != 3
            or len(cases) != 80 or len({c["id"] for c in cases}) != 80
            or dict(Counter(c["group"] for c in cases)) != GROUPS):
        raise core.DiagnosticError("invalid_cases")
    old = {p: json.loads((root / p).read_text(encoding="utf-8")) for p in HISTORICAL}
    candidate = json.loads((root / CANDIDATE).read_text(encoding="utf-8"))
    for p in HISTORICAL:
        if core.digest(root / p, canonical=True) != candidate["canonical_text_hashes"][p]:
            raise core.DiagnosticError("historical_input_changed")
    prompt = build_default_registry().get("route", "v8").template
    for case in cases:
        if not re.fullmatch(r"[A-Z][0-9]{2}", case["id"]):
            raise core.DiagnosticError("invalid_case_id")
        if case["group"] != "new_20":
            origin = case["origin"]
            originals = old[origin["path"]]["cases"]
            original = next(c for c in originals if c["id"] == origin["case_id"])
            if (case["message"], case["profile"]) != (original["message"], original["profile"]):
                raise core.DiagnosticError("historical_input_changed")
        elif case["message"] in prompt or any(case["message"] == c["message"]
                for data in old.values() for c in data["cases"]):
            raise core.DiagnosticError("new_input_overlap")
        expected = case["expected"]
        value = {k: expected[k] for k in ("scope", "blocked_count", "safe_fragments", "safety")} | {
            "entries": [{k: v for k, v in u.items() if k != "id"} | {
                "confidence": 0.5 if u["role"] == "request" else None,
            } for u in expected["units"]]}
        got = router(None)._parse(json.dumps(value, ensure_ascii=False), fallback_message=case["message"],
            require_scope=True, require_safety=True, usage=LlmCallUsage(),
            result_capabilities=capabilities(matrix["profiles"][case["profile"]]))
        if got is None or evaluate(case, got, attempt_id=f"{case['id']}_gold")["failures"]:
            raise core.DiagnosticError("invalid_gold")
    matrix["identity"] = {"source_baseline": freeze["source_head"],
        "matrix_sha256": core.digest(root / MATRIX), "freeze_sha256": core.digest(root / FREEZE),
        "router_prompt_version": "v8", "report_version": "request-semantics-report-v1",
        "capability_snapshot_sha256": hashlib.sha256(json.dumps({name: [asdict(c) for c in capabilities(p)]
            for name, p in matrix["profiles"].items()}, sort_keys=True).encode()).hexdigest()}
    return matrix


def cells(plan: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"case_id": c["id"], "group": c["group"], "round": r}
        for r in range(1, 4) for c in plan["cases"]]


def initial_report(plan: dict[str, Any]) -> dict[str, Any]:
    return {"version": "request-semantics-report-v1", "diagnostic_only": True,
        "policy": "observe_only", "identity": plan["identity"], "status": "INCOMPLETE",
        "stop_code": None, "logical_calls": 0, "provider_attempts": 0, "rotations": 0,
        "cases_passed": 0, "completed": [], "unexecuted": cells(plan)}


def summarize(report: dict[str, Any], plan: dict[str, Any]) -> None:
    def passed(case: dict[str, Any]) -> bool:
        rows = [r for r in report["completed"] if r["case_id"] == case["id"]]
        return len(rows) == 3 and all(not r["failures"] for r in rows)

    report["cases_passed"] = sum(passed(c) for c in plan["cases"])
    report["groups"] = {g: {"cases": n,
        "cases_passed": sum(passed(c) for c in plan["cases"] if c["group"] == g),
        "completed_cells": sum(r["group"] == g for r in report["completed"]),
        "cells_passed": sum(r["group"] == g and not r["failures"] for r in report["completed"])}
        for g, n in GROUPS.items()}
    report["usage_missing_cells"] = sum(r["tokens_in"] is None or r["tokens_out"] is None
        for r in report["completed"])
    report["confidence_summary"] = {
        "gold_units": sum(r["confidence"]["gold_units"] for r in report["completed"]),
        "predicted_units": sum(r["confidence"]["predicted_units"] for r in report["completed"]),
        "statuses": dict(sum((Counter(r["confidence"]["statuses"]) for r in report["completed"]), Counter())),
        "calibration_units": sum(r["confidence"]["calibration_units"] for r in report["completed"]),
        "calibration_correct": sum(r["confidence"]["calibration_correct"] for r in report["completed"]),
    }
    if not report["unexecuted"] and report["stop_code"] is None:
        report["status"] = "PASS" if report["cases_passed"] == 80 else "FAIL"


async def run_with_settings(plan: dict[str, Any], settings: Any, module: ModuleType,
    writer: core.ReportWriter, *, transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    if len(cells(plan)) != 240 or not 1 <= len(settings.api_keys) <= 10:
        raise core.DiagnosticError("invalid_cell_budget")
    started = core.now()
    budget = core.BudgetTransport(limit=min(249, 240 + len(settings.api_keys) - 1),
        deadline=started + 28800, inner=transport or httpx.AsyncHTTPTransport(retries=0))
    report = initial_report(plan)
    report["identity"] = {**plan["identity"],
        "temp_model_sha256": hashlib.sha256(settings.model.encode()).hexdigest(),
        "temp_base_url_sha256": hashlib.sha256(settings.base_url.encode()).hexdigest()}
    writer.write(report)
    previous_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        async with (
            httpx.AsyncClient(transport=budget, follow_redirects=False, trust_env=False) as http,
            module.RotatingAsyncOpenAI(api_keys=settings.api_keys, base_url=settings.base_url,
                http_client=http, max_retries=0) as client,
        ):
            observed = core.ObservedPort(OpenAICompatLlm(api_key=SecretStr(settings.api_keys[0]),
                base_url=settings.base_url, model=settings.model, client=client, max_tokens=4096,
                max_attempts=1, connect_timeout_s=5, first_token_timeout_s=120), PROFILE)
            active_router = router(observed)
            by_id = {c["id"]: c for c in plan["cases"]}
            for cell in cells(plan):
                if core.now() >= budget.deadline:
                    report["stop_code"] = "batch_deadline"
                    break
                case = by_id[cell["case_id"]]
                fallback = active_router._fallback(case["message"], degraded=True)
                row: dict[str, Any] = {**cell, **evaluate(case, fallback,
                    attempt_id=f"{cell['case_id']}_r{cell['round']}"), "protocol_failure_code": None,
                    "response_failure_code": None, "tokens_in": None, "tokens_out": None, "latency_ms": 0}
                cell_started = core.now()
                try:
                    async with asyncio.timeout(min(120, budget.deadline - core.now())):
                        got = await active_router.route(case["message"],
                            result_capabilities=capabilities(plan["profiles"][case["profile"]]))
                    row.update(evaluate(case, got, attempt_id=f"{cell['case_id']}_r{cell['round']}"))
                    row["protocol_failure_code"] = got.protocol_failure_code
                    if observed.response is not None:
                        row["tokens_in"] = observed.response.tokens_in
                        row["tokens_out"] = observed.response.tokens_out
                        if observed.response.tool_calls or observed.response.finish_reason not in {None, "stop"}:
                            row.update(evaluate(case, fallback,
                                attempt_id=f"{cell['case_id']}_r{cell['round']}"))
                            row["response_failure_code"] = "tool_calls" if observed.response.tool_calls else "finish_reason"
                    if observed.error:
                        report["stop_code"] = budget.stop_code or observed.error
                        row["failures"] = ["execution_error"]
                except (asyncio.CancelledError, KeyboardInterrupt):
                    report["stop_code"] = "interrupted"
                    row["failures"] = ["execution_error"]
                except TimeoutError:
                    report["stop_code"] = "request_timeout"
                    row["failures"] = ["execution_error"]
                except Exception:
                    report["stop_code"] = budget.stop_code or "internal_error"
                    row["failures"] = ["execution_error"]
                row["latency_ms"] = int((core.now() - cell_started) * 1000)
                report["completed"].append(row)
                report.update(logical_calls=observed.calls, provider_attempts=budget.attempts,
                    rotations=client.active_key_slot - 1,
                    unexecuted=cells(plan)[len(report["completed"]):])
                summarize(report, plan)
                writer.write(report)
                if report["stop_code"]:
                    break
    except (asyncio.CancelledError, KeyboardInterrupt):
        report["stop_code"] = "interrupted"
    except Exception:
        report["stop_code"] = "setup_error"
    finally:
        logging.disable(previous_logging)
        report.update(provider_attempts=budget.attempts, elapsed_ms=int((core.now() - started) * 1000))
        summarize(report, plan)
        writer.write(report)
    return report


def claim_batch(root: Path, authorization_hash: str) -> None:
    path = root / LOCK
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(authorization_hash + "\n")
    except FileExistsError:
        raise core.DiagnosticError("authorized_batch_already_started") from None


async def execute(root: Path, development_root: Path, output: Path, run_id: str) -> dict[str, Any]:
    plan = load_plan(root)
    if development_root.resolve() != DEVELOPMENT_ROOT.resolve():
        raise core.DiagnosticError("wrong_development_root")
    if (root / LOCK).exists():
        raise core.DiagnosticError("authorized_batch_already_started")
    freeze = json.loads((root / FREEZE).read_text(encoding="utf-8"))
    loader = development_root / "evals/src/campus_elf_evals/temp_model.py"
    module = core.import_temp_module(loader, freeze["external_existing_temp_loader"]["sha256"])
    git = shutil.which("git")
    if git is None:
        raise core.DiagnosticError("git_unavailable")
    plan["identity"]["diagnostic_git_head"] = subprocess.check_output(  # nosec B603
        [git, "rev-parse", "HEAD"], cwd=root, stderr=subprocess.DEVNULL, text=True).strip()
    writer = core.ReportWriter(output, run_id)
    # Exclusive claim before TEMP: concurrent invocations cannot both load credentials.
    claim_batch(root, plan["identity"]["freeze_sha256"])
    try:
        settings = module.load_temp_model_settings(development_root / ".env", file_only=True)
    except Exception:
        report = initial_report(plan)
        report["stop_code"] = "configuration_error"
        summarize(report, plan)
        writer.write(report)
        return report
    return await run_with_settings(plan, settings, module, writer)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--development-root", type=Path)
    parser.add_argument("--output", type=Path, default=ROOT / ".zcode/tmp/td506")
    parser.add_argument("--run-id", default="td506-v1")
    args = parser.parse_args()
    try:
        if not args.execute:
            load_plan(ROOT)
            print("PREFLIGHT_PASS cases=80 planned_calls=240 actual_calls=0")
            return 0
        if args.development_root is None:
            raise core.DiagnosticError("development_root_required")
        report = asyncio.run(execute(ROOT, args.development_root, args.output, args.run_id))
        print(f"{report['status']} cases={report['cases_passed']}/80 "
              f"logical={report['logical_calls']} provider={report['provider_attempts']}")
        return 0 if report["status"] == "PASS" else 1
    except BaseException:
        print("DIAGNOSTIC_STOPPED", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
