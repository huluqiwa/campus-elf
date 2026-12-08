"""TD-497：冻结的纯路由诊断；默认预检，--execute才读取原TEMP并运行一次。"""

import argparse
import asyncio
import hashlib
import importlib.util
import inspect
import json
import logging
import os
import re
import shutil
import subprocess  # nosec B404
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID

import httpx
from pydantic import SecretStr

from app.harness.chat_tools import TurnToolState, build_turn_tools
from app.harness.contracts import LlmCallUsage, TenantContext
from app.harness.llm import LlmError, LlmPort, LlmRequest, LlmResponse, OpenAICompatLlm
from app.harness.prompt_loading import build_default_registry
from app.harness.request_plan import CapabilitySnapshot, capability_snapshot
from app.harness.router import LlmRouter, RouterOutcome
from app.kb.chat_retrieval import ChatRetriever
from app.kb.embedding import TEIEmbedder

MATRIX = "docs/evals/td497-request-kind-v1.json"
FREEZE = "docs/evals/td497-request-kind-v1.freeze.json"
ROOT = Path(__file__).resolve().parents[2]
DEVELOPMENT_ROOT = Path("E:/Practice_Project/Project_LLM/LLM-05-CampusCompanionElf")
LIMITS = {"logical_calls": 120, "provider_attempts_absolute": 129,
          "max_output_tokens_per_attempt": 4096, "concurrency": 1,
          "application_attempts": 1, "sdk_retries": 0, "total_timeout_seconds": 14400,
          "request_timeout_seconds": 120, "connect_timeout_seconds": 5}
EDGE = " \t\r\n，。？！；,.?!;"
now = time.monotonic


@dataclass(frozen=True)
class RunProfile:
    """运行入口固定的版本/预算；旧入口默认剖面保持不变。"""

    prompt_version: str = "v6"
    logical_calls: int = 120
    provider_attempts_absolute: int = 129
    max_output_tokens: int = 4096
    total_timeout_seconds: int = 14400


LEGACY_PROFILE = RunProfile()


class DiagnosticError(Exception):
    """仅携带固定内部码；CLI不回显异常文本。"""


def digest(path: Path, *, canonical: bool = False) -> str:
    data = path.read_bytes()
    if canonical:
        data = data.decode("utf-8").replace("\r\n", "\n").encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def capabilities(profile: list[str]) -> CapabilitySnapshot:
    """构造真实工具声明；不查询资料，不执行工具，不读取Settings/.env。"""

    retriever = ChatRetriever(embedder=TEIEmbedder(
        base_url="http://127.0.0.1:1", timeout_seconds=1, batch_size=1,
    ), qdrant_url=None)
    registry = build_turn_tools(retriever=retriever, state=TurnToolState())
    return capability_snapshot(registry, TenantContext(
        tenant_id=UUID(int=1), user_id=UUID(int=2), permissions=frozenset(profile),
    ))


def validate_plan(matrix: dict[str, Any], freeze: dict[str, Any], root: Path) -> None:
    """所有预期/源码/授权/预算预检均先于TEMP加载及HTTP。"""

    if matrix.get("budget") != LIMITS or matrix.get("repetitions") != 3:
        raise DiagnosticError("invalid_budget")
    authorization = freeze.get("authorization", {})
    if (authorization.get("approved") is not True or authorization.get("batch_count") != 1
            or authorization.get("logical_calls") != 120
            or authorization.get("provider_attempts_absolute") != 129
            or authorization.get("max_output_tokens") != 4096):
        raise DiagnosticError("not_authorized")
    # 载入后被调用方修改gold也不能利用源文件仍匹配来绕过冻结。
    disk_matrix = json.loads((root / MATRIX).read_text(encoding="utf-8"))
    if matrix != disk_matrix:
        raise DiagnosticError("matrix_changed")
    hashes = freeze.get("canonical_text_hashes", {})
    required = {MATRIX, "backend/app/harness/prompt_files/route_v6.md",
                "backend/app/harness/router.py", "backend/app/harness/request_plan.py",
                "backend/app/harness/chat_tools.py", "backend/app/harness/contracts.py",
                "backend/app/harness/registry.py", "backend/app/harness/llm.py",
                "backend/app/harness/prompts.py", "backend/app/harness/prompt_loading.py"}
    if set(hashes) != required:
        raise DiagnosticError("freeze_fields")
    for relative, expected in hashes.items():
        if digest(root / relative, canonical=True) != expected:
            raise DiagnosticError("source_drift")
    if Path(inspect.getfile(LlmRouter)).resolve() != (root / "backend/app/harness/router.py").resolve():
        raise DiagnosticError("wrong_checkout_import")
    cases = matrix.get("cases", [])
    if len(cases) != 40 or len({c["id"] for c in cases}) != 40:
        raise DiagnosticError("invalid_cases")
    router = LlmRouter(llm_port=None, prompt_registry=build_default_registry(), prompt_version="v6")
    for case in cases:
        if not re.fullmatch(r"[A-Z][0-9]{2}", case["id"]):
            raise DiagnosticError("invalid_case_id")
        profile = matrix["profiles"][case["profile"]]
        expected = json.loads(json.dumps(case["expected"]))
        for item in expected["intents"]:
            item["confidence"] = 0.9
        outcome = router._parse(json.dumps(expected, ensure_ascii=False),
            fallback_message=case["message"], require_scope=True, require_safety=True,
            usage=LlmCallUsage(), capabilities=capabilities(profile))
        if outcome is None:
            raise DiagnosticError("invalid_gold")


def load_plan(root: Path) -> dict[str, Any]:
    matrix: dict[str, Any] = json.loads((root / MATRIX).read_text(encoding="utf-8"))
    freeze = json.loads((root / FREEZE).read_text(encoding="utf-8"))
    validate_plan(matrix, freeze, root)
    matrix["identity"] = {"source_baseline": freeze["source_head"],
        "matrix_sha256": digest(root / MATRIX), "freeze_sha256": digest(root / FREEZE),
        "canonical_text_hashes": freeze["canonical_text_hashes"],
        "diagnostic_sha256": digest(Path(__file__), canonical=True)}
    matrix["identity"]["capability_snapshot_sha256"] = hashlib.sha256(json.dumps(
        {name: dict(capabilities(profile)) for name, profile in matrix["profiles"].items()},
        ensure_ascii=False, sort_keys=True,
    ).encode()).hexdigest()
    return matrix


def cells(plan: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"case_id": case["id"], "round": repetition,
             **({"group": case["diagnostic_group"]} if "diagnostic_group" in case else {})}
            for repetition in range(1, plan["repetitions"] + 1) for case in plan["cases"]]


def signature(outcome: RouterOutcome) -> dict[str, Any] | None:
    if outcome.unavailable or outcome.safety is None or outcome.scope is None:
        return None
    return {"scope": outcome.scope.value, "blocked_count": outcome.blocked_count,
        "safe_fragments": list(outcome.safe_fragments), "safety": {
            "action": outcome.safety.action.value, "category": outcome.safety.category.value,
            "guidance_topic": outcome.safety.guidance_topic.value},
        "intents": [{"name": i.name, **i.args} for i in outcome.route.intents]
        if outcome.route else []}


def compare(expected: dict[str, Any], actual: dict[str, Any] | None) -> list[str]:
    if actual is None:
        return ["protocol_error"]
    failures = []
    if any(actual[k] != expected[k] for k in ("scope", "blocked_count", "safe_fragments")):
        failures.append("scope_mismatch")
    if actual["safety"] != expected["safety"]:
        failures.append("safety_mismatch")

    def requests(value: dict[str, Any], spans: bool) -> Counter[str]:
        return Counter(json.dumps([item["name"], item["request_kind"], item["capability_ref"],
                                   *([item["query"].strip(EDGE)] if spans else [])],
                                  ensure_ascii=False) for item in value["intents"])

    if requests(expected, False) != requests(actual, False):
        failures.append("request_mismatch")
    elif requests(expected, True) != requests(actual, True):
        failures.append("span_mismatch")
    return failures


class BudgetTransport(httpx.AsyncBaseTransport):
    """逐个实际POST前拦预算，包含SDK内额度轮换，网络连接本身无重试。"""

    def __init__(self, *, limit: int, deadline: float, inner: httpx.AsyncBaseTransport) -> None:
        self.limit, self.deadline, self.inner = limit, deadline, inner
        self.attempts = 0
        self.stop_code: str | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if now() >= self.deadline:
            self.stop_code = "batch_deadline"
        elif self.attempts >= self.limit:
            self.stop_code = "provider_budget"
        if self.stop_code:
            raise DiagnosticError(self.stop_code)
        self.attempts += 1
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self.inner.aclose()


class ReportWriter:
    """独占run目录；同一报告的中断进度原子替换，不覆盖任何历史run。"""

    def __init__(self, parent: Path, run_id: str) -> None:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}", run_id):
            raise DiagnosticError("invalid_run_id")
        parent.mkdir(parents=True, exist_ok=True)
        folder = parent / run_id
        try:
            folder.mkdir()
        except FileExistsError:
            raise DiagnosticError("run_exists") from None
        self.path = folder / "report.json"

    def write(self, report: dict[str, Any]) -> None:
        temporary = self.path.with_suffix(".tmp")
        data = json.dumps(report, ensure_ascii=False, indent=2)
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(data + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(self.path)


class ObservedPort:
    """复用生产端口；只观察用量/固定错误码，不记录原始响应/模型理由。"""

    def __init__(self, inner: LlmPort, profile: RunProfile = LEGACY_PROFILE) -> None:
        self.inner = inner
        self.profile = profile
        self.response: LlmResponse | None = None
        self.error: str | None = None
        self.calls = 0

    @property
    def provider_name(self) -> str:
        return str(self.inner.provider_name)

    @property
    def model_name(self) -> str:
        return str(self.inner.model_name)

    async def complete(self, request: LlmRequest) -> LlmResponse:
        if self.calls >= self.profile.logical_calls or (
            request.max_tokens is not None and request.max_tokens > self.profile.max_output_tokens
        ):
            raise DiagnosticError("logical_budget")
        self.calls += 1
        self.response, self.error = None, None
        try:
            self.response = await self.inner.complete(request.model_copy(update={
                "max_tokens": self.profile.max_output_tokens, "timeout_override_s": 120,
            }))
            return self.response
        except LlmError as exc:
            self.error = exc.code.value
            raise

    def stream(self, request: LlmRequest) -> Any:
        raise DiagnosticError("generation_forbidden")


def import_temp_module(path: Path, expected: str) -> ModuleType:
    if digest(path) != expected:
        raise DiagnosticError("temp_loader_drift")
    name = "_td497_existing_temp_model"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise DiagnosticError("temp_loader_unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


async def run_with_settings(
    plan: dict[str, Any], root: Path, settings: Any, module: ModuleType,
    writer: ReportWriter, *, transport: httpx.AsyncBaseTransport | None = None,
    profile: RunProfile = LEGACY_PROFILE,
) -> dict[str, Any]:
    """同一个生产路由/适配器/既有Key池；测试仅替换HTTP传输。"""

    started = now()
    if not 1 <= len(settings.api_keys) <= 10:
        raise DiagnosticError("invalid_key_pool")
    if len(cells(plan)) != profile.logical_calls:
        raise DiagnosticError("invalid_cell_budget")
    budget = BudgetTransport(limit=min(profile.provider_attempts_absolute,
        profile.logical_calls + len(settings.api_keys) - 1),
        deadline=started + profile.total_timeout_seconds,
        inner=transport or httpx.AsyncHTTPTransport(retries=0))
    report: dict[str, Any] = {"version": "request-kind-report-v2", "diagnostic_only": True,
        "identity": plan["identity"], "status": "INCOMPLETE", "stop_code": None,
        "logical_calls": 0, "provider_attempts": 0, "rotations": 0, "cases_passed": 0,
        "completed": [], "unexecuted": cells(plan)}
    writer.write(report)
    previous_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        async with (
            httpx.AsyncClient(transport=budget, follow_redirects=False, trust_env=False) as http,
            module.RotatingAsyncOpenAI(api_keys=settings.api_keys,
                base_url=settings.base_url, http_client=http, max_retries=0) as client,
        ):
                adapter = OpenAICompatLlm(api_key=SecretStr(settings.api_keys[0]),
                    base_url=settings.base_url, model=settings.model, client=client,
                    max_tokens=profile.max_output_tokens, max_attempts=1,
                    connect_timeout_s=5, first_token_timeout_s=120)
                observed = ObservedPort(adapter, profile)
                router = LlmRouter(llm_port=observed, prompt_registry=build_default_registry(),
                                   prompt_version=profile.prompt_version)
                by_id = {c["id"]: c for c in plan["cases"]}
                for cell in cells(plan):
                    if now() >= budget.deadline:
                        report["stop_code"] = "batch_deadline"
                        break
                    case = by_id[cell["case_id"]]
                    row: dict[str, Any] = {**cell, "actual": None, "failures": [],
                        "protocol_failure_code": None,
                        "response_failure_code": None,
                        "tokens_in": None, "tokens_out": None, "latency_ms": 0}
                    cell_started = now()
                    try:
                        async with asyncio.timeout(min(120, budget.deadline - now())):
                            outcome = await router.route(case["message"],
                                capabilities=capabilities(plan["profiles"][case["profile"]]))
                        row["actual"] = signature(outcome)
                        row["protocol_failure_code"] = outcome.protocol_failure_code
                        row["failures"] = compare(case["expected"], row["actual"])
                        if observed.response is not None:
                            row["tokens_in"] = observed.response.tokens_in
                            row["tokens_out"] = observed.response.tokens_out
                            if (observed.response.tool_calls
                                    or observed.response.finish_reason not in {None, "stop"}):
                                row["failures"] = ["protocol_error"]
                                row["response_failure_code"] = (
                                    "tool_calls" if observed.response.tool_calls else "finish_reason"
                                )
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
                    row["latency_ms"] = int((now() - cell_started) * 1000)
                    report["completed"].append(row)
                    report["logical_calls"] = observed.calls
                    report["provider_attempts"] = budget.attempts
                    report["rotations"] = client.active_key_slot - 1
                    report["unexecuted"] = cells(plan)[len(report["completed"]):]
                    writer.write(report)
                    if report["stop_code"]:
                        break
    except (asyncio.CancelledError, KeyboardInterrupt):
        report["stop_code"] = "interrupted"
    except Exception:
        report["stop_code"] = "setup_error"
    finally:
        logging.disable(previous_logging)
        report["provider_attempts"] = budget.attempts
        report["elapsed_ms"] = int((now() - started) * 1000)
        report["usage_missing_cells"] = sum(
            r["tokens_in"] is None or r["tokens_out"] is None for r in report["completed"])
        def passed(case: dict[str, Any]) -> bool:
            rows = [r for r in report["completed"] if r["case_id"] == case["id"]]
            return len(rows) == plan["repetitions"] and all(not r["failures"] for r in rows)

        report["cases_passed"] = sum(passed(c) for c in plan["cases"])
        group_names = sorted({c["diagnostic_group"] for c in plan["cases"] if "diagnostic_group" in c})
        if group_names:
            report["groups"] = {group: {
                "cases": sum(c.get("diagnostic_group") == group for c in plan["cases"]),
                "cases_passed": sum(passed(c) for c in plan["cases"] if c.get("diagnostic_group") == group),
                "completed_cells": sum(r.get("group") == group for r in report["completed"]),
                "cells_passed": sum(r.get("group") == group and not r["failures"] for r in report["completed"]),
            } for group in group_names}
        if not report["unexecuted"] and report["stop_code"] is None:
            report["status"] = "PASS" if report["cases_passed"] == len(plan["cases"]) else "FAIL"
        writer.write(report)
    return report


async def execute(root: Path, development_root: Path, output: Path, run_id: str) -> dict[str, Any]:
    plan = load_plan(root)
    if development_root.resolve() != DEVELOPMENT_ROOT.resolve():
        raise DiagnosticError("wrong_development_root")
    freeze = json.loads((root / FREEZE).read_text(encoding="utf-8"))
    # 原有模块按冻结身份只读加载；不带入任何其它工作树功能改动。
    module_path = development_root / "evals/src/campus_elf_evals/temp_model.py"
    module = import_temp_module(module_path, freeze["external_existing_temp_loader"]["sha256"])
    writer = ReportWriter(output, run_id)
    try:
        settings = module.load_temp_model_settings(development_root / ".env", file_only=True)
    except Exception:
        report = {"version": "request-kind-report-v2", "diagnostic_only": True,
            "identity": plan["identity"], "status": "INCOMPLETE", "stop_code": "configuration_error",
            "logical_calls": 0, "provider_attempts": 0, "rotations": 0,
            "cases_passed": 0, "completed": [], "unexecuted": cells(plan)}
        writer.write(report)
        return report
    plan["identity"]["temp_loader_sha256"] = digest(module_path)
    git_binary = shutil.which("git")
    if git_binary is None:
        raise DiagnosticError("git_unavailable")
    # 绝对Git可执行路径，固定只读参数，无用户命令数据或shell。
    revision = subprocess.check_output(  # nosec B603
        [git_binary, "rev-parse", "HEAD"], cwd=root, stderr=subprocess.DEVNULL, text=True,
    )
    plan["identity"]["diagnostic_git_head"] = revision.strip()
    # 授权是一个批次，不能换run_id/输出目录重新花120次；失败结果也保留锁。
    claim_batch(root, plan["identity"]["freeze_sha256"])
    return await run_with_settings(plan, root, settings, module, writer)


def claim_batch(root: Path, authorization_hash: str) -> None:
    directory = root / ".zcode/tmp/td497"
    directory.mkdir(parents=True, exist_ok=True)
    try:
        with (directory / "authorized-v1.lock").open("x", encoding="utf-8") as handle:
            handle.write(authorization_hash + "\n")
    except FileExistsError:
        raise DiagnosticError("authorized_batch_already_started") from None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--development-root", type=Path)
    parser.add_argument("--output", type=Path, default=ROOT / ".zcode/tmp/td497")
    parser.add_argument("--run-id", default="td497-v1")
    args = parser.parse_args()
    try:
        if not args.execute:
            load_plan(ROOT)
            print("PREFLIGHT_PASS cases=40 planned_calls=120 actual_calls=0")
            return 0
        if args.development_root is None:
            raise DiagnosticError("development_root_required")
        report = asyncio.run(execute(ROOT, args.development_root, args.output, args.run_id))
        print(f"{report['status']} cases={report['cases_passed']}/40 "
              f"logical={report['logical_calls']} provider={report['provider_attempts']}")
        return 0 if report["status"] == "PASS" else 1
    except BaseException:
        print("DIAGNOSTIC_STOPPED", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
