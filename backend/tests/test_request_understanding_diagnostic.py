"""TD-503：双输入组、预算、冻结预检与脱敏报告；零真实模型调用。"""

import asyncio
import copy
import importlib.util
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.test_request_kind_diagnostic import fake_settings, local_temp_module, response_for

ROOT = Path(__file__).resolve().parents[2]


def load_script() -> Any:
    spec = importlib.util.spec_from_file_location("_td503_under_test", ROOT / "backend/scripts/request_understanding_diagnostic.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


diag = load_script()


def current_test_freeze() -> dict[str, Any]:
    """In-memory mock identity only; historical batch authorization/file is immutable."""
    freeze: dict[str, Any] = json.loads((ROOT / diag.FREEZE).read_text(encoding="utf-8"))
    freeze["canonical_text_hashes"] = {p: diag.core.digest(ROOT / p, canonical=True)
        for p in diag.required_sources(ROOT)}
    return freeze


@pytest.fixture(autouse=True)
def offline_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    original = diag.validate_freeze

    def validate(freeze: dict[str, Any], root: Path) -> None:
        # Only load_plan mock tests substitute the historical input identity;
        # direct preflight mutation tests supply a current explicit test fixture.
        if freeze == json.loads((ROOT / diag.FREEZE).read_text(encoding="utf-8")):
            freeze = current_test_freeze()
        original(freeze, root)

    monkeypatch.setattr(diag, "validate_freeze", validate)


def test_actual_historical_cli_source_drift_is_rejected() -> None:
    actual = load_script()
    with pytest.raises(actual.core.DiagnosticError, match=r"freeze_fields|source_drift"):
        actual.load_plan(ROOT)


def test_authorized_plan_keeps_old_inputs_and_two_groups() -> None:
    plan = diag.load_plan(ROOT)
    assert len(plan["cases"]) == 60 and len(diag.core.cells(plan)) == 180
    old = json.loads((ROOT / diag.BASELINE).read_text(encoding="utf-8"))
    assert [{k: v for k, v in c.items() if k != "diagnostic_group"} for c in plan["cases"][:40]] == old["cases"]
    assert diag.PROFILE.prompt_version == "v7" and diag.PROFILE.logical_calls == 180


@pytest.mark.parametrize("mutation,expected", [
    ("unapproved", "not_authorized"), ("budget", "invalid_budget"),
    ("hash", "source_drift"), ("fields", "freeze_fields"),
    ("groups", "invalid_groups"), ("runner", "runner_not_frozen"),
])
def test_preflight_rejects_before_temp_or_network(mutation: str, expected: str) -> None:
    freeze = current_test_freeze()
    if mutation == "unapproved":
        freeze["authorization"]["approved"] = False
    elif mutation == "budget":
        freeze["budget"]["logical_calls"] = 181
    elif mutation == "hash":
        freeze["canonical_text_hashes"][diag.BASELINE] = "0" * 64
    elif mutation == "fields":
        freeze["canonical_text_hashes"].pop(diag.BASELINE)
    elif mutation == "groups":
        freeze["input_groups"].reverse()
    else:
        freeze["binding"] = "prepared_not_executable"
    with pytest.raises(diag.core.DiagnosticError, match=expected):
        diag.validate_freeze(freeze, ROOT)


@pytest.mark.parametrize("rotation", [False, True])
async def test_business_sdk_v7_reports_180_cells_and_groups(tmp_path: Path, rotation: bool) -> None:
    plan = diag.load_plan(ROOT)
    sent: list[dict[str, Any]] = []
    successes = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal successes
        data = json.loads(request.content)
        sent.append(data)
        if rotation and len(sent) <= 9:
            return httpx.Response(429, json={"error": {"code": "insufficient_quota", "message": "insufficient_quota"}})
        case = plan["cases"][successes % 60]
        successes += 1
        return httpx.Response(200, json={"id": "fixture", "model": "mock", "usage": {
            "prompt_tokens": 30, "completion_tokens": 20}, "choices": [{"index": 0,
            "finish_reason": "stop", "message": {"role": "assistant", "content": response_for(case)}}]})

    report = await diag.core.run_with_settings(plan, ROOT,
        fake_settings(tuple(f"fixture-{i}" for i in range(10)) if rotation else ("fixture",)),
        local_temp_module(), diag.core.ReportWriter(tmp_path, "business"),
        profile=diag.PROFILE, transport=httpx.MockTransport(handler))
    assert report["status"] == "PASS" and report["cases_passed"] == 60
    assert report["logical_calls"] == 180 and report["provider_attempts"] == (189 if rotation else 180)
    assert report["groups"]["baseline"]["cases_passed"] == 40
    assert report["groups"]["baseline"]["completed_cells"] == 120
    assert report["groups"]["new_inputs"]["cases_passed"] == 20
    assert report["groups"]["new_inputs"]["completed_cells"] == 60
    assert not report["unexecuted"] and len(report["completed"]) == 180
    assert all(s["max_tokens"] == 4096 and s["temperature"] == 0 for s in sent)
    assert all(len(s["messages"]) == 2 and not s.get("tools") for s in sent)
    assert all("实验空间" in s["messages"][0]["content"] for s in sent)
    assert "fixture" not in json.dumps(report) and "diagnostic.test" not in json.dumps(report)


async def test_protocol_code_and_nonprotocol_finish_reason_separate(tmp_path: Path) -> None:
    plan = diag.load_plan(ROOT)
    index = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal index
        case = plan["cases"][index % 60]
        value = "not-json-sensitive" if index == 0 else response_for(case)
        reason = "length" if index == 1 else "stop"
        index += 1
        return httpx.Response(200, json={"id": "fixture", "model": "mock", "choices": [{"index": 0,
            "finish_reason": reason, "message": {"role": "assistant", "content": value}}]})

    report = await diag.core.run_with_settings(plan, ROOT, fake_settings(), local_temp_module(),
        diag.core.ReportWriter(tmp_path, "invalid"), profile=diag.PROFILE, transport=httpx.MockTransport(handler))
    first, second = report["completed"][:2]
    assert first["protocol_failure_code"] == "json_missing" and first["response_failure_code"] is None
    assert second["protocol_failure_code"] is None and second["response_failure_code"] == "finish_reason"
    assert report["status"] == "FAIL" and report["cases_passed"] == 58
    assert "not-json-sensitive" not in json.dumps(report)


async def test_transport_failure_stops_without_retry_or_no_info(tmp_path: Path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("private-provider-url", request=request)

    report = await diag.core.run_with_settings(diag.load_plan(ROOT), ROOT, fake_settings(), local_temp_module(),
        diag.core.ReportWriter(tmp_path, "timeout"), profile=diag.PROFILE, transport=httpx.MockTransport(handler))
    assert report["status"] == "INCOMPLETE" and report["logical_calls"] == report["provider_attempts"] == 1
    assert len(report["unexecuted"]) == 179
    assert report["completed"][0]["failures"] == ["execution_error"]
    assert report["completed"][0]["protocol_failure_code"] is None
    assert "private-provider-url" not in json.dumps(report)


def test_once_per_authorized_batch_not_run_id(tmp_path: Path) -> None:
    diag.claim_batch(tmp_path, "fixture")
    with pytest.raises(diag.core.DiagnosticError, match="authorized_batch_already_started"):
        diag.claim_batch(tmp_path, "different-run-id")


def test_dry_run_no_configuration(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    monkeypatch.setattr(diag.sys, "argv", ["diagnostic"])
    monkeypatch.setattr(diag, "execute", lambda *args: pytest.fail("no execution"))
    assert diag.main() == 0
    assert "actual_calls=0" in capsys.readouterr().out


async def test_configuration_failure_no_batch_or_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Module:
        @staticmethod
        def load_temp_model_settings(path: Path, *, file_only: bool) -> Any:
            assert file_only and path == tmp_path / ".env"
            raise ValueError("private-key")

    monkeypatch.setattr(diag, "DEVELOPMENT_ROOT", tmp_path)
    monkeypatch.setattr(diag.core, "import_temp_module", lambda *args: Module)
    lock = ROOT / ".zcode/tmp/td503/authorized-v1.lock"
    if lock.exists():
        pytest.skip("一次真实批次锁已存在，禁止再次进入配置加载")
    report = await diag.execute(ROOT, tmp_path, tmp_path / "reports", "config")
    assert report["stop_code"] == "configuration_error" and report["logical_calls"] == 0
    assert len(report["unexecuted"]) == 180 and "private-key" not in json.dumps(report)
    assert not (ROOT / ".zcode/tmp/td503/authorized-v1.lock").exists()


def test_in_memory_changed_gold_is_rejected() -> None:
    plan = diag.load_plan(ROOT)
    changed = copy.deepcopy(plan)
    changed["cases"][0]["message"] = "different"
    with pytest.raises(diag.core.DiagnosticError, match="matrix_changed"):
        diag.validate_execution_plan(changed, ROOT)


async def test_interruption_and_unexecuted_groups_remain_incomplete(tmp_path: Path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError

    writer = diag.core.ReportWriter(tmp_path, "interrupted")
    report = await diag.core.run_with_settings(diag.load_plan(ROOT), ROOT, fake_settings(), local_temp_module(),
        writer, profile=diag.PROFILE, transport=httpx.MockTransport(handler))
    assert report["status"] == "INCOMPLETE" and report["stop_code"] == "interrupted"
    assert len(report["unexecuted"]) == 179 and report["groups"]["new_inputs"]["completed_cells"] == 0
    assert json.loads(writer.path.read_text())["status"] == "INCOMPLETE"


async def test_execute_rejects_before_configuration_on_bad_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def stopped(root: Path) -> Any:
        raise diag.core.DiagnosticError("source_drift")

    monkeypatch.setattr(diag, "load_plan", stopped)
    monkeypatch.setattr(diag.core, "import_temp_module", lambda *args: pytest.fail("must not load config"))
    with pytest.raises(diag.core.DiagnosticError, match="source_drift"):
        await diag.execute(ROOT, tmp_path, tmp_path / "reports", "stopped")
    assert not (tmp_path / "reports").exists()


def test_import_from_other_checkout_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze = current_test_freeze()
    monkeypatch.setattr(diag.inspect, "getfile", lambda obj: str(ROOT / "different.py"))
    with pytest.raises(diag.core.DiagnosticError, match="wrong_checkout_import"):
        diag.validate_freeze(freeze, ROOT)


async def test_hard_logical_limit_before_181st_call() -> None:
    from app.harness.llm import LlmMessage, LlmRequest, LlmResponse
    from tests.support.llm import FakeLlm

    fake = FakeLlm(complete_scripts=[LlmResponse(text="{}") for _ in range(180)])
    observed = diag.core.ObservedPort(fake, diag.PROFILE)
    request = LlmRequest(messages=[LlmMessage(role="user", content="fixture")])
    for _ in range(180):
        await observed.complete(request)
    with pytest.raises(diag.core.DiagnosticError, match="logical_budget"):
        await observed.complete(request)
    assert len(fake.requests) == 180


async def test_hard_provider_limit_before_190th_request() -> None:
    sent = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        return httpx.Response(200)

    budget = diag.core.BudgetTransport(limit=189, deadline=diag.core.now()+60,
        inner=httpx.MockTransport(handler))
    async with httpx.AsyncClient(transport=budget) as client:
        for _ in range(189):
            await client.post("http://diagnostic.test")
        with pytest.raises(diag.core.DiagnosticError, match="provider_budget"):
            await client.post("http://diagnostic.test")
    assert sent == budget.attempts == 189
