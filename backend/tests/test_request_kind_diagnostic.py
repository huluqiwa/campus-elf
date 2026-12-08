"""TD-497：诊断入口预检、预算与报告结果；零真实模型调用。"""

import asyncio
import copy
import importlib.util
import json
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_script() -> Any:
    spec = importlib.util.spec_from_file_location("_td497_diagnostic_under_test",
        ROOT / "backend/scripts/request_kind_diagnostic.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


diag = _load_script()


def fake_settings(keys: tuple[str, ...] = ("fixture-key",)) -> Any:
    return SimpleNamespace(api_keys=keys, base_url="http://diagnostic.test", model="mock")


def local_temp_module() -> ModuleType:
    path = ROOT / "evals/src/campus_elf_evals/temp_model.py"
    return cast(ModuleType, diag.import_temp_module(path, diag.digest(path)))


def current_test_freeze() -> dict[str, Any]:
    """仅内存mock测试身份；不改历史文件或授予新真实调用预算。"""
    freeze: dict[str, Any] = json.loads((ROOT / diag.FREEZE).read_text(encoding="utf-8"))
    freeze["canonical_text_hashes"] = {
        path: diag.digest(ROOT / path, canonical=True) for path in freeze["canonical_text_hashes"]
    }
    return freeze


def offline_plan() -> dict[str, Any]:
    matrix: dict[str, Any] = json.loads((ROOT / diag.MATRIX).read_text(encoding="utf-8"))
    diag.validate_plan(matrix, current_test_freeze(), ROOT)
    matrix["identity"] = {"test_only": True}
    return matrix


def test_historical_freeze_rejects_parser_drift_before_configuration() -> None:
    with pytest.raises(diag.DiagnosticError, match=r"^source_drift$"):
        diag.load_plan(ROOT)


def test_offline_plan_has_120_cells_and_uses_current_router() -> None:
    plan = offline_plan()
    assert len(plan["cases"]) == 40
    assert len(diag.cells(plan)) == 120
    assert plan["budget"]["max_output_tokens_per_attempt"] == 4096


@pytest.mark.parametrize("change", ["budget", "query", "duplicate", "ref", "authorization", "drift"])
def test_preflight_rejects_before_configuration(tmp_path: Path, change: str) -> None:
    matrix = json.loads((ROOT / diag.MATRIX).read_text(encoding="utf-8"))
    freeze = current_test_freeze()
    if change == "budget":
        matrix["budget"]["logical_calls"] = 121
    elif change == "query":
        matrix["cases"][0]["expected"]["intents"][0]["query"] = "not in input"
    elif change == "duplicate":
        matrix["cases"][1]["id"] = matrix["cases"][0]["id"]
    elif change == "ref":
        matrix["cases"][0]["expected"]["intents"][0]["capability_ref"] = "kb.search"
    elif change == "authorization":
        freeze["authorization"]["approved"] = False
    else:
        freeze["canonical_text_hashes"][diag.MATRIX] = "0" * 64
    expected = {"budget": "invalid_budget", "query": "matrix_changed",
                "duplicate": "matrix_changed", "ref": "matrix_changed",
                "authorization": "not_authorized", "drift": "source_drift"}[change]
    with pytest.raises(diag.DiagnosticError, match=f"^{expected}$"):
        diag.validate_plan(matrix, freeze, ROOT)


def test_compare_distinguishes_semantics_spans_and_protocol() -> None:
    plan = offline_plan()
    expected = copy.deepcopy(plan["cases"][0]["expected"])
    assert diag.compare(expected, expected) == []
    punctuation = copy.deepcopy(expected)
    punctuation["intents"][0]["query"] += "？"
    assert diag.compare(expected, punctuation) == []
    changed = copy.deepcopy(expected)
    changed["intents"][0]["request_kind"] = "operation"
    assert "request_mismatch" in diag.compare(expected, changed)
    changed = copy.deepcopy(expected)
    changed["intents"][0]["query"] = "不要" + changed["intents"][0]["query"]
    assert diag.compare(expected, changed) == ["span_mismatch"]
    assert diag.compare(expected, None) == ["protocol_error"]


def test_compare_multiset_keeps_duplicates_and_ignores_order() -> None:
    case = next(c for c in offline_plan()["cases"] if c["id"] == "M03")
    actual = copy.deepcopy(case["expected"])
    actual["intents"].reverse()
    assert diag.compare(case["expected"], actual) == []
    actual["intents"].append(actual["intents"][0])
    assert "request_mismatch" in diag.compare(case["expected"], actual)


async def test_provider_budget_is_checked_before_each_post() -> None:
    sent: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    transport = diag.BudgetTransport(limit=2, deadline=diag.now() + 60,
                                     inner=httpx.MockTransport(handler))
    async with httpx.AsyncClient(transport=transport) as client:
        await client.post("http://diagnostic.test/a")
        await client.post("http://diagnostic.test/a")
        with pytest.raises(diag.DiagnosticError):
            await client.post("http://diagnostic.test/a")
    assert len(sent) == 2 and transport.attempts == 2


async def test_provider_deadline_prevents_network() -> None:
    def forbidden(request: httpx.Request) -> httpx.Response:
        pytest.fail("must not send")
    transport = diag.BudgetTransport(limit=129, deadline=diag.now() - 1,
                                     inner=httpx.MockTransport(forbidden))
    with pytest.raises(diag.DiagnosticError):
        await transport.handle_async_request(httpx.Request("POST", "http://diagnostic.test"))
    assert transport.attempts == 0


def test_writer_is_atomic_exclusive_and_has_no_secret_data(tmp_path: Path) -> None:
    writer = diag.ReportWriter(tmp_path, "run-1")
    writer.write({"status": "INCOMPLETE", "completed": []})
    writer.write({"status": "FAIL", "completed": [{"case_id": "K01"}]})
    assert json.loads(writer.path.read_text())["status"] == "FAIL"
    assert not list(writer.path.parent.glob("*.tmp"))
    with pytest.raises(diag.DiagnosticError):
        diag.ReportWriter(tmp_path, "run-1")
    with pytest.raises(diag.DiagnosticError):
        diag.ReportWriter(tmp_path, "../elsewhere")


def response_for(case: dict[str, Any]) -> str:
    value = copy.deepcopy(case["expected"])
    for item in value["intents"]:
        item["confidence"] = 0.9
    return json.dumps(value, ensure_ascii=False)


async def test_business_entry_reports_all_120_cells_without_judge(tmp_path: Path) -> None:
    plan = offline_plan()
    state = {"index": 0}
    requests: list[dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        data = json.loads(request.content)
        requests.append(data)
        case = plan["cases"][state["index"] % 40]
        state["index"] += 1
        return httpx.Response(200, json={"id": "fixture", "model": "mock",
            "object": "chat.completion", "choices": [{"index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": response_for(case)}}]})

    report = await diag.run_with_settings(
        plan, ROOT, fake_settings(), local_temp_module(),
        diag.ReportWriter(tmp_path, "business"), transport=httpx.MockTransport(handler),
    )
    assert report["status"] == "PASS" and report["logical_calls"] == 120
    assert report["version"] == "request-kind-report-v2"
    assert all(r["protocol_failure_code"] is None for r in report["completed"])
    assert report["provider_attempts"] == 120 and len(report["unexecuted"]) == 0
    assert len(requests) == 120 and all(r["max_tokens"] == 4096 for r in requests)
    assert all(r["temperature"] == 0 and r["reasoning_effort"] == "none" for r in requests)
    assert all(len(r["messages"]) == 2 and not r.get("tools") for r in requests)
    assert all(c["tokens_in"] is None and c["tokens_out"] is None for c in report["completed"])
    saved = json.dumps(report, ensure_ascii=False)
    assert "fixture-key" not in saved and "diagnostic.test" not in saved
    assert "choices" not in saved and "api_key" not in saved


async def test_failure_is_not_retried_or_counted_as_no_information(tmp_path: Path) -> None:
    plan = offline_plan()
    sent = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        raise httpx.ConnectError("sensitive-provider-message", request=request)

    report = await diag.run_with_settings(
        plan, ROOT, fake_settings(), local_temp_module(),
        diag.ReportWriter(tmp_path, "failed"), transport=httpx.MockTransport(handler),
    )
    assert sent == 1 and report["status"] == "INCOMPLETE"
    assert len(report["unexecuted"]) == 119 and report["logical_calls"] == 1
    assert "sensitive-provider-message" not in json.dumps(report)


@pytest.mark.parametrize("invalid,code", [
    ("", "json_missing"), ('{"scope":}', "json_invalid"),
    ('{"scope":"allow"}', "top_fields"),
])
async def test_invalid_output_counts_failure_but_does_not_retry(
    tmp_path: Path, invalid: str, code: str,
) -> None:
    plan = offline_plan()
    index = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal index
        case = plan["cases"][index % 40]
        value = invalid if index == 0 else response_for(case)
        index += 1
        return httpx.Response(200, json={"id": "fixture", "model": "mock",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": value}}]})

    report = await diag.run_with_settings(
        plan, ROOT, fake_settings(), local_temp_module(),
        diag.ReportWriter(tmp_path, "empty"), transport=httpx.MockTransport(handler),
    )
    assert report["status"] == "FAIL" and report["provider_attempts"] == 120
    assert report["cases_passed"] == 39 and report["completed"][0]["failures"] == ["protocol_error"]
    assert report["completed"][0]["protocol_failure_code"] == code
    assert all(row["protocol_failure_code"] is None for row in report["completed"][1:])


async def test_internal_exception_is_execution_error_not_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = offline_plan()

    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("private-provider-text")

    monkeypatch.setattr(diag.LlmRouter, "route", broken)
    report = await diag.run_with_settings(plan, ROOT, fake_settings(), local_temp_module(),
        diag.ReportWriter(tmp_path, "internal"), transport=httpx.MockTransport(lambda req: httpx.Response(200)))
    assert report["stop_code"] == "internal_error"
    assert report["completed"][0]["failures"] == ["execution_error"]
    assert report["completed"][0]["protocol_failure_code"] is None
    assert report["provider_attempts"] == 0
    assert "private-provider-text" not in json.dumps(report)


def test_historical_report_retains_unknown_protocol_reasons() -> None:
    path = ROOT / "docs/evals/td497-request-kind-v1-20261208.json"
    assert diag.digest(path) == "a62fcf891249d04a6fb1f99e5d2f9e9a5e438673c4e6fd9cf53b7fa9c9cad9a4"
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["version"] == "td497-report-v1"
    failed = [row for row in report["completed"] if "protocol_error" in row["failures"]]
    assert len(failed) == 15
    assert all("protocol_failure_code" not in row for row in failed)


async def test_interruption_keeps_incomplete_report(tmp_path: Path) -> None:
    plan = offline_plan()

    async def handler(request: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError

    writer = diag.ReportWriter(tmp_path, "cancelled")
    report = await diag.run_with_settings(
        plan, ROOT, fake_settings(), local_temp_module(), writer,
        transport=httpx.MockTransport(handler),
    )
    assert report["status"] == "INCOMPLETE"
    assert json.loads(writer.path.read_text())["stop_code"] == "interrupted"


def test_one_authorized_batch_cannot_restart_under_another_run_id(tmp_path: Path) -> None:
    diag.claim_batch(tmp_path, "fixture-authorization")
    with pytest.raises(diag.DiagnosticError):
        diag.claim_batch(tmp_path, "fixture-authorization")
    assert (tmp_path / ".zcode/tmp/td497/authorized-v1.lock").read_text().strip() == "fixture-authorization"


@pytest.mark.parametrize("failure", ["timeout", "rate_limit", "exhausted"])
async def test_nonquota_failure_has_no_retry_and_exhausted_pool_stops(
    tmp_path: Path, failure: str,
) -> None:
    sent = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        if failure == "timeout":
            raise httpx.ReadTimeout("secret-url-or-provider-text", request=request)
        code = "insufficient_quota" if failure == "exhausted" else "rate_limit"
        return httpx.Response(429, json={"error": {"message": code, "code": code}})

    report = await diag.run_with_settings(
        offline_plan(), ROOT, fake_settings(("fixture-key-1", "fixture-key-2")),
        local_temp_module(), diag.ReportWriter(tmp_path, failure),
        transport=httpx.MockTransport(handler),
    )
    assert report["status"] == "INCOMPLETE"
    assert sent == (2 if failure == "exhausted" else 1)
    assert report["provider_attempts"] == sent and report["logical_calls"] == 1
    assert len(report["unexecuted"]) == 119
    assert "secret-url-or-provider-text" not in json.dumps(report)


@pytest.mark.parametrize("frozen_external", [False, True])
async def test_full_ten_key_rotation_stays_within_129_actual_requests(
    tmp_path: Path, frozen_external: bool,
) -> None:
    plan = offline_plan()
    requests: list[httpx.Request] = []
    success = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal success
        requests.append(request)
        if len(requests) <= 9:
            return httpx.Response(429, json={"error": {
                "message": "insufficient_quota", "code": "insufficient_quota",
            }})
        case = plan["cases"][success % 40]
        success += 1
        return httpx.Response(200, json={"id": "fixture", "model": "mock",
            "usage": {"prompt_tokens": 31, "completion_tokens": 24, "total_tokens": 55},
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": response_for(case)}}]})

    settings = fake_settings(tuple(f"fixture-key-{i}" for i in range(10)))
    module = local_temp_module()
    if frozen_external:
        path = diag.DEVELOPMENT_ROOT / "evals/src/campus_elf_evals/temp_model.py"
        if not path.exists():
            pytest.skip("原开发目录仅本机具备；CI仍验证仓库同协议轮换")
        freeze = json.loads((ROOT / diag.FREEZE).read_text(encoding="utf-8"))
        module = diag.import_temp_module(path, freeze["external_existing_temp_loader"]["sha256"])
    report = await diag.run_with_settings(plan, ROOT, settings, module,
        diag.ReportWriter(tmp_path, "rotate"), transport=httpx.MockTransport(handler))
    assert report["status"] == "PASS"
    assert report["logical_calls"] == 120 and report["provider_attempts"] == 129
    assert report["rotations"] == 9
    assert [r.headers["authorization"] for r in requests[:10]] == [
        f"Bearer fixture-key-{i}" for i in range(10)
    ]
    assert all(r.headers["authorization"] == "Bearer fixture-key-9" for r in requests[10:])
    assert report["completed"][0]["tokens_in"] == 31
    assert report["completed"][0]["tokens_out"] == 24
    assert "fixture-key" not in json.dumps(report)


def test_default_cli_only_preflights_without_loading_configuration(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("dry run must not load temporary config or execute")

    monkeypatch.setattr(diag, "execute", forbidden)
    monkeypatch.setattr(diag.sys, "argv", ["request_kind_diagnostic.py"])
    assert diag.main() == 2
    assert "DIAGNOSTIC_STOPPED" in capsys.readouterr().err


async def test_execute_refuses_alternate_configuration_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(diag, "load_plan", lambda root: offline_plan())
    with pytest.raises(diag.DiagnosticError, match=r"^wrong_development_root$"):
        await diag.execute(ROOT, tmp_path, tmp_path / "out", "wrong-root")
    assert not (tmp_path / "out").exists()


def test_temp_module_identity_is_checked_before_import(tmp_path: Path) -> None:
    path = tmp_path / "untrusted.py"
    path.write_text("raise RuntimeError('must not execute')", encoding="utf-8")
    with pytest.raises(diag.DiagnosticError):
        diag.import_temp_module(path, "0" * 64)


async def test_configuration_failure_does_not_leak_or_start_a_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = ModuleType("fixture_temp")
    seen: list[tuple[Path, bool]] = []

    def load(path: Path, *, file_only: bool) -> Any:
        seen.append((path, file_only))
        raise ValueError("fixture-secret-or-url")

    module.load_temp_model_settings = load  # type: ignore[attr-defined]
    monkeypatch.setattr(diag, "DEVELOPMENT_ROOT", tmp_path)
    monkeypatch.setattr(diag, "import_temp_module", lambda *args: module)
    monkeypatch.setattr(diag, "load_plan", lambda root: offline_plan())
    report = await diag.execute(ROOT, tmp_path, tmp_path / "out", "config")
    assert seen == [(tmp_path / ".env", True)]
    assert report["stop_code"] == "configuration_error" and report["logical_calls"] == 0
    assert len(report["unexecuted"]) == 120
    assert "fixture-secret-or-url" not in json.dumps(report)
