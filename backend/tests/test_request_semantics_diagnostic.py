"""TD-506 diagnostic: real SDK/router/projection, mocked HTTP only."""

import copy
import inspect
import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
from scripts import request_kind_diagnostic as core
from scripts import request_semantics_diagnostic as diag

from app.harness.contracts import LlmCallUsage
from tests.test_request_kind_diagnostic import fake_settings, local_temp_module

ROOT = Path(__file__).resolve().parents[2]


def plan() -> dict[str, Any]:
    data: dict[str, Any] = json.loads((ROOT / diag.MATRIX).read_text(encoding="utf-8"))
    data["identity"] = {"test_only": True}
    return data


def payload(case: dict[str, Any], score: float = 0.91) -> dict[str, Any]:
    expected = case["expected"]
    return {k: expected[k] for k in ("scope", "blocked_count", "safe_fragments", "safety")} | {
        "entries": [{k: v for k, v in unit.items() if k != "id"} | {
            "confidence": score if unit["role"] == "request" else None,
        } for unit in expected["units"]],
    }


def outcome(case: dict[str, Any], value: dict[str, Any] | None = None) -> Any:
    return diag.router(None)._parse(json.dumps(value or payload(case), ensure_ascii=False),
        fallback_message=case["message"], require_scope=True, require_safety=True,
        usage=LlmCallUsage(), result_capabilities=diag.capabilities(plan()["profiles"][case["profile"]]))


def test_all_gold_keeps_both_mapping_stages_and_full_confidence_population() -> None:
    for case in plan()["cases"]:
        got = outcome(case)
        assert got is not None
        actual = diag.evaluate(case, got, attempt_id=f"{case['id']}_r1")
        assert not actual["failures"], (case["id"], actual)
        assert actual["confidence"]["gold_units"] == len(case["expected"]["units"])
        saved = json.dumps(actual, ensure_ascii=False)
        assert case["message"] not in saved
        assert "query" not in saved


def test_wrong_semantics_cannot_pass_because_server_fallback_is_same() -> None:
    case = next(c for c in plan()["cases"] if c["id"] == "N07")
    value = payload(case, 0.99)
    value["entries"][0]["request_mode"] = "ask_capability"
    got = outcome(case, value)
    actual = diag.evaluate(case, got, attempt_id="N07_r1")
    assert actual["failures"] == ["semantic_mismatch"]
    assert actual["confidence"]["units"][0]["correct"] is False
    assert actual["confidence"]["units"][0]["reported_confidence"] == 0.99


def test_final_projection_really_keeps_trailing_context() -> None:
    case = next(c for c in plan()["cases"] if c["id"] == "N02")
    assert case["expected"]["pre_execution_mapping"] != case["expected"]["final_execution_plan"]
    wrong = copy.deepcopy(case)
    wrong["expected"]["final_execution_plan"] = wrong["expected"]["pre_execution_mapping"]
    result = diag.evaluate(wrong, outcome(case), attempt_id="N02_r1")
    assert result["failures"] == ["final_plan_mismatch"]


def current_freeze() -> dict[str, Any]:
    return {"binding": "executable_frozen", "router_prompt_version": "v8",
        "budget": copy.deepcopy(diag.BUDGET), "repetitions": 3,
        "authorization": {"approved": True, "batch_count": 1, "logical_calls": 240,
            "provider_attempts_absolute": 249, "max_output_tokens": 4096},
        "sources": [{"path": p, "canonical_sha256": core.digest(ROOT / p, canonical=True)}
            for p in sorted(diag.required_sources(ROOT))]}


@pytest.mark.parametrize("mutation,code", [
    ("unapproved", "not_authorized"), ("budget", "invalid_budget"),
    ("hash", "source_drift"), ("missing", "freeze_fields"),
    ("duplicate", "freeze_fields"), ("candidate", "runner_not_frozen"),
])
def test_preflight_rejects_invalid_identity(mutation: str, code: str) -> None:
    freeze = current_freeze()
    if mutation == "unapproved":
        freeze["authorization"]["approved"] = False
    elif mutation == "budget":
        freeze["budget"]["logical_calls"] = 241
    elif mutation == "hash":
        freeze["sources"][0]["canonical_sha256"] = "0" * 64
    elif mutation == "missing":
        freeze["sources"].pop()
    elif mutation == "duplicate":
        freeze["sources"].append(freeze["sources"][0])
    else:
        freeze["binding"] = "prepared_not_executable"
    with pytest.raises(core.DiagnosticError, match=code):
        diag.validate_freeze(freeze, ROOT)


def test_wrong_checkout_import_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze = current_freeze()
    monkeypatch.setattr(inspect, "getfile", lambda obj: ROOT / "other_checkout.py")
    with pytest.raises(core.DiagnosticError, match="wrong_checkout_import"):
        diag.validate_freeze(freeze, ROOT)


def test_missing_units_and_split_spans_keep_full_denominator() -> None:
    case = next(c for c in plan()["cases"] if c["id"] == "N04")
    value = payload(case)
    value["entries"] = value["entries"][:1]
    result = diag.evaluate(case, outcome(case, value), attempt_id="N04_r1")
    assert result["confidence"]["gold_units"] == 2
    assert result["confidence"]["predicted_units"] == 1
    assert result["confidence"]["statuses"]["missing_unit"] == 1
    assert "semantic_mismatch" in result["failures"]
    value["entries"][0]["query"] = "说明本校陶艺窑的使用规定"
    result = diag.evaluate(case, outcome(case, value), attempt_id="N04_r1")
    assert result["confidence"]["statuses"]["span_unmatched"] >= 1


def test_same_anchor_duplicate_labels_remain_ambiguous_not_best_score_match() -> None:
    case = next(c for c in plan()["cases"] if c["id"] == "N07")
    value = payload(case, 0.1)
    duplicate = copy.deepcopy(value["entries"][0])
    duplicate.update(confidence=0.99, request_mode="ask_capability")
    value["entries"].append(duplicate)
    result = diag.evaluate(case, outcome(case, value), attempt_id="N07_r1")
    assert result["confidence"]["statuses"]["alignment_ambiguous"] == 3
    assert result["confidence"]["calibration_units"] == 0
    assert "semantic_mismatch" in result["failures"]


def test_projection_scope_invalidated_score_is_not_eligible() -> None:
    case = next(c for c in plan()["cases"] if c["id"] == "N01")
    value = payload(case)
    value["entries"][0]["query"] = "本校胶片冲洗间"
    got = outcome(case, value)
    from dataclasses import replace

    got = replace(got, semantic_entries=tuple(replace(u, invalidated=True) for u in got.semantic_entries))
    result = diag.evaluate(case, got, attempt_id="N01_r1")
    assert result["confidence"]["calibration_units"] == 0
    assert "scope_invalidated" in result["confidence"]["statuses"]


@pytest.mark.parametrize("rotation", [False, True])
async def test_business_sdk_v8_full_batch_observes_confidence_without_tools(
    tmp_path: Path, rotation: bool,
) -> None:
    data = plan()
    sent: list[dict[str, Any]] = []
    successes = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal successes
        sent.append(json.loads(request.content))
        if rotation and len(sent) <= 9:
            return httpx.Response(429, json={"error": {"code": "insufficient_quota", "message": "insufficient_quota"}})
        case = data["cases"][successes % 80]
        successes += 1
        return httpx.Response(200, json={"id": "fixture", "model": "mock", "usage": {
            "prompt_tokens": 30, "completion_tokens": 20}, "choices": [{"index": 0,
            "finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(payload(case), ensure_ascii=False)}}]})

    report = await diag.run_with_settings(data,
        fake_settings(tuple(f"fixture-{i}" for i in range(10)) if rotation else ("fixture-key",)),
        local_temp_module(), core.ReportWriter(tmp_path, "business"), transport=httpx.MockTransport(handler))
    assert report["status"] == "PASS" and report["cases_passed"] == 80
    assert report["logical_calls"] == 240 and report["provider_attempts"] == (249 if rotation else 240)
    assert report["rotations"] == (9 if rotation else 0)
    assert not report["unexecuted"] and len(report["completed"]) == 240
    assert report["groups"]["historical_40"]["cells_passed"] == 120
    assert report["groups"]["historical_20"]["cells_passed"] == 60
    assert report["groups"]["new_20"]["cells_passed"] == 60
    assert report["confidence_summary"]["calibration_units"] > 240
    assert report["confidence_summary"]["calibration_correct"] == report["confidence_summary"]["calibration_units"]
    assert report["usage_missing_cells"] == 0
    assert all(s["max_tokens"] == 4096 and s["temperature"] == 0 and s["reasoning_effort"] == "none" for s in sent)
    assert all(len(s["messages"]) == 2 and not s.get("tools") for s in sent)
    assert all("campus.navigate" not in s["messages"][0]["content"] for s in sent)
    saved = json.dumps(report, ensure_ascii=False)
    assert all(secret not in saved for secret in ("fixture-key", "diagnostic.test", "query", "choices", "entries"))


@pytest.mark.parametrize("failure,expected", [
    ("connect", "INCOMPLETE"), ("timeout", "INCOMPLETE"), ("interrupt", "INCOMPLETE"),
    ("protocol", "FAIL"), ("finish_reason", "FAIL"), ("tools", "FAIL"), ("semantic", "FAIL"),
])
async def test_execution_failures_stop_but_content_failures_continue_no_retry(
    tmp_path: Path, failure: str, expected: str,
) -> None:
    data = plan()
    sent = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        index = sent
        sent += 1
        if index == 0:
            if failure == "connect":
                raise httpx.ConnectError("sensitive-error", request=request)
            if failure == "timeout":
                raise TimeoutError("sensitive-error")
            if failure == "interrupt":
                import asyncio

                raise asyncio.CancelledError()
        case = data["cases"][index % 80]
        value = payload(case)
        if index == 0 and failure == "semantic":
            value["entries"][0].update(desired_result="state_change", confidence=0.99)
        text = '{"scope":}' if index == 0 and failure == "protocol" else json.dumps(value, ensure_ascii=False)
        message: dict[str, Any] = {"role": "assistant", "content": text}
        if index == 0 and failure == "tools":
            message["tool_calls"] = [{"id": "fixture", "type": "function", "function": {
                "name": "kb.search", "arguments": "{}"}}]
        return httpx.Response(200, json={"id": "fixture", "model": "mock", "choices": [{"index": 0,
            "finish_reason": "length" if index == 0 and failure == "finish_reason" else "stop",
            "message": message}]})

    writer = core.ReportWriter(tmp_path, failure)
    report = await diag.run_with_settings(data, fake_settings(), local_temp_module(), writer,
        transport=httpx.MockTransport(handler))
    assert report["status"] == expected
    assert sent == (1 if expected == "INCOMPLETE" else 240)
    assert len(report["unexecuted"]) == (239 if expected == "INCOMPLETE" else 0)
    assert "sensitive-error" not in json.dumps(report)
    assert not list(writer.path.parent.glob("*.tmp"))
    if failure == "semantic":
        assert report["cases_passed"] == 79
        assert report["completed"][0]["confidence"]["units"][0]["correct"] is False
    if failure == "protocol":
        assert report["completed"][0]["protocol_failure_code"] == "json_invalid"
        assert report["completed"][0]["confidence"]["calibration_units"] == 0
    if failure == "finish_reason":
        assert report["completed"][0]["response_failure_code"] == "finish_reason"
        assert report["completed"][0]["confidence"]["calibration_units"] == 0
    if failure == "tools":
        assert report["completed"][0]["response_failure_code"] == "tool_calls"
        assert report["completed"][0]["confidence"]["calibration_units"] == 0


def test_one_batch_lock_is_exclusive_and_separate_from_spent_v7(tmp_path: Path) -> None:
    diag.claim_batch(tmp_path, "approved-freeze")
    assert (tmp_path / diag.LOCK).read_text().strip() == "approved-freeze"
    with pytest.raises(core.DiagnosticError, match="authorized_batch_already_started"):
        diag.claim_batch(tmp_path, "another")


async def test_execute_rejects_invalid_plan_before_temp_import(monkeypatch: pytest.MonkeyPatch) -> None:
    def reject(root: Path) -> Any:
        raise core.DiagnosticError("not_authorized")

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("must not load TEMP")

    monkeypatch.setattr(diag, "load_plan", reject)
    monkeypatch.setattr(core, "import_temp_module", forbidden)
    with pytest.raises(core.DiagnosticError, match="not_authorized"):
        await diag.execute(ROOT, diag.DEVELOPMENT_ROOT, ROOT / ".zcode/tmp/td506", "must-not-start")


async def test_existing_lock_prevents_temp_import(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag, "load_plan", lambda root: plan())
    diag.claim_batch(tmp_path, "already-started")

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("must not load TEMP")

    monkeypatch.setattr(core, "import_temp_module", forbidden)
    with pytest.raises(core.DiagnosticError, match="authorized_batch_already_started"):
        await diag.execute(tmp_path, diag.DEVELOPMENT_ROOT, tmp_path, "must-not-start")


def test_low_confidence_correct_request_does_not_trigger_clarification() -> None:
    case = plan()["cases"][0]
    result = diag.evaluate(case, outcome(case, payload(case, 0.01)), attempt_id="K01_r1")
    assert not result["failures"]
    assert result["confidence"]["units"][0]["effective_confidence"] == 0.01
    assert result["confidence"]["units"][0]["correct"] is True


async def test_provider_250th_request_is_blocked_before_transport() -> None:
    sent = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        return httpx.Response(200, json={})

    budget = core.BudgetTransport(limit=249, deadline=core.now() + 60, inner=httpx.MockTransport(handler))
    async with httpx.AsyncClient(transport=budget) as client:
        for _ in range(249):
            await client.post("http://diagnostic.test")
        with pytest.raises(core.DiagnosticError, match="provider_budget"):
            await client.post("http://diagnostic.test")
    assert sent == 249


async def test_logical_241st_request_is_blocked_before_model() -> None:
    from app.harness.llm import LlmMessage, LlmRequest
    from tests.support.llm import FakeLlm

    observed = core.ObservedPort(FakeLlm(), diag.PROFILE)
    observed.calls = 240
    with pytest.raises(core.DiagnosticError, match="logical_budget"):
        await observed.complete(LlmRequest(messages=[LlmMessage(role="user", content="fixture")]))


async def test_configuration_failure_is_redacted_and_batch_cannot_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    data = plan()
    data["identity"]["freeze_sha256"] = "approved"
    monkeypatch.setattr(diag, "load_plan", lambda root: data)
    path = tmp_path / diag.FREEZE
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"external_existing_temp_loader": {"sha256": "fixture"}}))
    reads = 0

    def settings(path: Path, *, file_only: bool) -> Any:
        nonlocal reads
        reads += 1
        assert file_only and (tmp_path / diag.LOCK).exists()
        raise ValueError("private-key-error")

    monkeypatch.setattr(core, "import_temp_module", lambda *args: SimpleNamespace(load_temp_model_settings=settings))
    monkeypatch.setattr(subprocess, "check_output", lambda *args, **kwargs: "fixture-head")
    report = await diag.execute(tmp_path, diag.DEVELOPMENT_ROOT, tmp_path / "runs", "config")
    assert report["status"] == "INCOMPLETE" and report["stop_code"] == "configuration_error"
    assert len(report["unexecuted"]) == 240 and report["logical_calls"] == 0
    assert "private-key-error" not in json.dumps(report)
    with pytest.raises(core.DiagnosticError, match="authorized_batch_already_started"):
        await diag.execute(tmp_path, diag.DEVELOPMENT_ROOT, tmp_path / "runs", "second")
    assert reads == 1


def test_historical_freeze_refuses_current_sources_before_loading_temp(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("preflight must not import TEMP")

    monkeypatch.setattr(core, "import_temp_module", forbidden)
    # The executed TD-506 identity stays frozen; adding v9 must not authorize replay.
    with pytest.raises(core.DiagnosticError, match=r"^freeze_fields$"):
        diag.load_plan(ROOT)
    original = json.loads((ROOT / diag.MATRIX).read_text(encoding="utf-8"))
    assert len(original["cases"]) == 80 and len(diag.cells(original)) == 240
    freeze = json.loads((ROOT / diag.FREEZE).read_text(encoding="utf-8"))
    assert freeze["router_prompt_version"] == "v8"
