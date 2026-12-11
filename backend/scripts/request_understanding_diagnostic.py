"""TD-503：固定v7/60×3；默认零调用预检，--execute执行一次已批准批次。"""

import argparse
import asyncio
import hashlib
import inspect
import json
import shutil
import subprocess  # nosec B404
import sys
from pathlib import Path
from typing import Any

from scripts import request_kind_diagnostic as core

from app.harness.contracts import LlmCallUsage
from app.harness.prompt_loading import build_default_registry
from app.harness.router import LlmRouter

ROOT = Path(__file__).resolve().parents[2]
BASELINE = "docs/evals/td497-request-kind-v1.json"
NEW_INPUTS = "docs/evals/td503-v7-holdout-v1.json"
FREEZE = "docs/evals/td503-v7-v1.freeze.json"
DEVELOPMENT_ROOT = Path("E:/Practice_Project/Project_LLM/LLM-05-CampusCompanionElf")
PROFILE = core.RunProfile(prompt_version="v7", logical_calls=180,
    provider_attempts_absolute=189, max_output_tokens=4096, total_timeout_seconds=21600)
GROUPS = [{"name": "baseline", "path": BASELINE, "cases": 40},
          {"name": "new_inputs", "path": NEW_INPUTS, "cases": 20}]
BUDGET = {"logical_calls": 180, "provider_attempts_absolute": 189,
          "max_output_tokens_per_attempt": 4096, "concurrency": 1, "application_attempts": 1,
          "sdk_retries": 0, "total_timeout_seconds": 21600,
          "request_timeout_seconds": 120, "connect_timeout_seconds": 5}


def required_sources(root: Path) -> set[str]:
    """闭合当前app源码与全部版本化资源；新文件也会触发身份漂移。"""
    paths = {p.relative_to(root).as_posix() for p in (root / "backend/app").rglob("*")
             if p.is_file() and p.suffix in {".py", ".md", ".json"}}
    return paths | {BASELINE, NEW_INPUTS, "backend/scripts/request_kind_diagnostic.py",
                    "backend/scripts/request_understanding_diagnostic.py",
                    "evals/src/campus_elf_evals/temp_model.py", "backend/uv.lock", "backend/pyproject.toml",
                    "docs/evals/td497-request-kind-v1.freeze.json",
                    "docs/evals/td497-request-kind-v1-20261208.json"}


def validate_freeze(freeze: dict[str, Any], root: Path) -> None:
    if freeze.get("binding") != "executable_frozen" or freeze.get("router_prompt_version") != "v7":
        raise core.DiagnosticError("runner_not_frozen")
    if freeze.get("budget") != BUDGET or freeze.get("repetitions") != 3:
        raise core.DiagnosticError("invalid_budget")
    authorization = freeze.get("authorization", {})
    if (authorization.get("approved") is not True or authorization.get("batch_count") != 1
            or authorization.get("logical_calls") != 180
            or authorization.get("provider_attempts_absolute") != 189
            or authorization.get("max_output_tokens") != 4096):
        raise core.DiagnosticError("not_authorized")
    if freeze.get("input_groups") != GROUPS:
        raise core.DiagnosticError("invalid_groups")
    hashes = freeze.get("canonical_text_hashes", {})
    if set(hashes) != required_sources(root):
        raise core.DiagnosticError("freeze_fields")
    for path, expected in hashes.items():
        if core.digest(root / path, canonical=True) != expected:
            raise core.DiagnosticError("source_drift")
    imported: list[tuple[Any, str]] = [
        (LlmRouter, "backend/app/harness/router.py"),
        (core.run_with_settings, "backend/scripts/request_kind_diagnostic.py"),
        (load_plan, "backend/scripts/request_understanding_diagnostic.py"),
    ]
    for obj, path in imported:
        if Path(inspect.getfile(obj)).resolve() != (root / path).resolve():
            raise core.DiagnosticError("wrong_checkout_import")


def load_plan(root: Path) -> dict[str, Any]:
    freeze = json.loads((root / FREEZE).read_text(encoding="utf-8"))
    validate_freeze(freeze, root)
    old = json.loads((root / BASELINE).read_text(encoding="utf-8"))
    legacy = json.loads((root / "docs/evals/td497-request-kind-v1.freeze.json").read_text(encoding="utf-8"))
    if core.digest(root / BASELINE, canonical=True) != legacy["canonical_text_hashes"][BASELINE]:
        raise core.DiagnosticError("historical_input_changed")
    new = json.loads((root / NEW_INPUTS).read_text(encoding="utf-8"))
    if new["profiles"] != old["profiles"] or new["comparison"] != old["comparison"]:
        raise core.DiagnosticError("input_contract_mismatch")
    cases = []
    router = LlmRouter(llm_port=None, prompt_registry=build_default_registry(), prompt_version="v7")
    prompt = build_default_registry().get("route", "v7").template
    for group, data in zip(GROUPS, [old, new], strict=True):
        if len(data["cases"]) != group["cases"] or data["repetitions"] != 3:
            raise core.DiagnosticError("invalid_cases")
        for original in data["cases"]:
            case = {**original, "diagnostic_group": group["name"]}
            expected = json.loads(json.dumps(case["expected"]))
            for item in expected["intents"]:
                item["confidence"] = 0.9
            if router._parse(json.dumps(expected, ensure_ascii=False), fallback_message=case["message"],
                require_scope=True, require_safety=True, usage=LlmCallUsage(),
                capabilities=core.capabilities(old["profiles"][case["profile"]])) is None:
                raise core.DiagnosticError("invalid_gold")
            if group["name"] == "new_inputs" and (
                case["message"] in prompt or any(case["message"] == c["message"] for c in old["cases"])
            ):
                raise core.DiagnosticError("new_input_overlap")
            cases.append(case)
    if len({c["id"] for c in cases}) != 60:
        raise core.DiagnosticError("duplicate_case_id")
    snapshots = {name: dict(core.capabilities(profile)) for name, profile in old["profiles"].items()}
    return {"cases": cases, "repetitions": 3, "profiles": old["profiles"], "budget": BUDGET,
        "identity": {"source_baseline": freeze["source_head"], "freeze_sha256": core.digest(root / FREEZE),
            "canonical_text_hashes": freeze["canonical_text_hashes"],
            "router_prompt_version": "v7", "report_version": "request-kind-report-v2",
            "capability_snapshot_sha256": hashlib.sha256(json.dumps(snapshots,
                ensure_ascii=False, sort_keys=True).encode()).hexdigest()}}


def validate_execution_plan(plan: dict[str, Any], root: Path) -> None:
    if plan != load_plan(root):
        raise core.DiagnosticError("matrix_changed")


def claim_batch(root: Path, authorization_hash: str) -> None:
    directory = root / ".zcode/tmp/td503"
    directory.mkdir(parents=True, exist_ok=True)
    try:
        with (directory / "authorized-v1.lock").open("x", encoding="utf-8") as handle:
            handle.write(authorization_hash + "\n")
    except FileExistsError:
        raise core.DiagnosticError("authorized_batch_already_started") from None


async def execute(root: Path, development_root: Path, output: Path, run_id: str) -> dict[str, Any]:
    plan = load_plan(root)
    validate_execution_plan(plan, root)
    if development_root.resolve() != DEVELOPMENT_ROOT.resolve():
        raise core.DiagnosticError("wrong_development_root")
    if (root / ".zcode/tmp/td503/authorized-v1.lock").exists():
        raise core.DiagnosticError("authorized_batch_already_started")
    freeze = json.loads((root / FREEZE).read_text(encoding="utf-8"))
    module_path = development_root / "evals/src/campus_elf_evals/temp_model.py"
    module = core.import_temp_module(module_path, freeze["external_existing_temp_loader"]["sha256"])
    writer = core.ReportWriter(output, run_id)
    try:
        settings = module.load_temp_model_settings(development_root / ".env", file_only=True)
    except Exception:
        report = {"version": "request-kind-report-v2", "diagnostic_only": True,
            "identity": plan["identity"], "status": "INCOMPLETE", "stop_code": "configuration_error",
            "logical_calls": 0, "provider_attempts": 0, "rotations": 0,
            "cases_passed": 0, "completed": [], "unexecuted": core.cells(plan)}
        writer.write(report)
        return report
    git_binary = shutil.which("git")
    if git_binary is None:
        raise core.DiagnosticError("git_unavailable")
    revision = subprocess.check_output(  # nosec B603
        [git_binary, "rev-parse", "HEAD"], cwd=root, stderr=subprocess.DEVNULL, text=True,
    )
    plan["identity"]["diagnostic_git_head"] = revision.strip()
    plan["identity"]["temp_loader_sha256"] = core.digest(module_path)
    claim_batch(root, plan["identity"]["freeze_sha256"])
    return await core.run_with_settings(plan, root, settings, module, writer, profile=PROFILE)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--development-root", type=Path)
    parser.add_argument("--output", type=Path, default=ROOT / ".zcode/tmp/td503")
    parser.add_argument("--run-id", default="td503-v1")
    args = parser.parse_args()
    try:
        if not args.execute:
            load_plan(ROOT)
            print("PREFLIGHT_PASS cases=60 planned_calls=180 actual_calls=0")
            return 0
        if args.development_root is None:
            raise core.DiagnosticError("development_root_required")
        report = asyncio.run(execute(ROOT, args.development_root, args.output, args.run_id))
        print(f"{report['status']} cases={report['cases_passed']}/60 "
              f"logical={report['logical_calls']} provider={report['provider_attempts']}")
        return 0 if report["status"] == "PASS" else 1
    except BaseException:
        print("DIAGNOSTIC_STOPPED", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
