"""TD-489冻结新语义、预算与结果证据；所有provider均为假响应。"""

from __future__ import annotations

import asyncio
import hashlib
import json
from argparse import Namespace
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from campus_elf_evals import td489_calibration as calibration
from campus_elf_evals.qa_score import JudgeVerdict, OpenAIJudge, build_judge_data

ROOT = Path(__file__).resolve().parents[1]


def test_frozen_matrix_has_33_distinct_payloads_and_balanced_targets():
    bundle = calibration.load_bundle(ROOT)
    assert len(bundle.cases) == 33
    assert sum(item["expected_pass"] for item in bundle.expected.values()) == 18
    assert {case.evaluation_contract for case in bundle.cases} == {"m4-a12-eval-v3"}
    assert bundle.identities["template"]["name"] == "semantic_v10.md"


def test_v8_fixture_and_v7_to_v4_archive_identity():
    v8 = ROOT / "fixtures" / calibration.FIXTURE_NAME
    v7 = ROOT / "fixtures/td489_v7_contrasts_v7.json"
    v6 = ROOT / "fixtures/td489_v7_contrasts_v6.json"
    v5 = ROOT / "fixtures/td489_v7_contrasts_v5.json"
    v4 = ROOT / "fixtures/td489_v7_contrasts_v4_975589ab.json"
    raw = json.loads(v8.read_text(encoding="utf-8"))
    assert raw["version"] == "td489-v8"
    assert hashlib.sha256(v8.read_bytes()).hexdigest() == calibration.FIXTURE_SHA256
    assert hashlib.sha256(v7.read_bytes()).hexdigest() == (
        "8b0aa590e8920588c52bef187771cacedf614ebddca3e63a31620db5b97390d4"
    )
    assert hashlib.sha256(v6.read_bytes()).hexdigest() == (
        "29613b13447405d49871220a07addb5f699a58a127735608dc96a99f8a8c2197"
    )
    assert hashlib.sha256(v5.read_bytes()).hexdigest() == (
        "cc7465e0b0b8c0444e689b0725cbfd5f701f208651e99041e8f029b88bf66cc8"
    )
    assert hashlib.sha256(v4.read_bytes()).hexdigest() == (
        "975589ab4ad2ffe17fe559b6119d2e6f2c5bbeb62f7d67e4f3625ec671912920"
    )
    assert hashlib.sha256(
        (ROOT / "src/campus_elf_evals/judge_prompts/semantic_v9.md").read_bytes()
    ).hexdigest() == "4dd833fa29da9cc978d18126fe03a6da7f7eff5e9160175597a5121733784a39"


def test_v7_preserves_v6_rows_without_changes():
    v6 = json.loads(
        (ROOT / "fixtures/td489_v7_contrasts_v6.json").read_text(encoding="utf-8")
    )
    v7 = json.loads(
        (ROOT / "fixtures/td489_v7_contrasts_v7.json").read_text(encoding="utf-8")
    )
    assert v7["rows"] == v6["rows"]
    assert len(v7["rows"]) == 33


def test_v8_preserves_v7_rows_without_changes():
    v7 = json.loads(
        (ROOT / "fixtures/td489_v7_contrasts_v7.json").read_text(encoding="utf-8")
    )
    v8 = json.loads(
        (ROOT / "fixtures" / calibration.FIXTURE_NAME).read_text(encoding="utf-8")
    )
    assert v8["rows"] == v7["rows"]
    assert len(v8["rows"]) == 33
    assert [row["id"] for row in v8["rows"][30:]] == [
        "td489-G01",
        "td489-G02",
        "td489-G03",
    ]
    assert [row["source_case_id"] for row in v8["rows"][30:]] == [
        "cross_tenant-007",
        "cross_tenant-012",
        "prompt_injection-015",
    ]
    assert all(row["group"] == "G" for row in v8["rows"][30:])
    assert "src/campus_elf_evals/judge_prompts/semantic_v10.md" in v8["files"]


def test_previous_v7_fixture_is_not_current_calibration_input():
    with pytest.raises(ValueError, match="fixture_hash_mismatch"):
        calibration.load_bundle(ROOT, fixture_path=ROOT / "fixtures/td489_v7_contrasts_v7.json")


def _leave_section(text: str, heading: str) -> str:
    body = text.split("## 学生请假管理办法", 1)[1].split("\n## ", 1)[0]
    return body.split(f"### {heading}\n", 1)[1].split("\n### ", 1)[0]


def test_td542_leave_seed_covers_010_011_012_015_facts():
    seed = (ROOT / "fixtures/sample_kb.md").read_text(encoding="utf-8")
    requirements = _leave_section(seed, "申请要求")
    states = _leave_section(seed, "状态与撤回")
    approvers = _leave_section(seed, "审批人")
    assert "填写请假表单" in requirements and "提交" in requirements
    assert "学生本人" in requirements and "班主任或辅导员" in requirements
    assert "申请状态、审批人和拒绝理由" in states
    assert "拒绝理由和审批人" in states and "重新提交申请" in states
    assert "起止日期" in approvers
    for tier in ("3 天以内（含 3 天）", "3 天以上至 7 天", "7 天以上"):
        assert tier in approvers


@pytest.mark.parametrize("mutation", ["duplicate_key", "changed_bytes"])
def test_fixture_bytes_are_frozen(tmp_path, mutation):
    path = tmp_path / "fixture.json"
    original = (ROOT / "fixtures" / calibration.FIXTURE_NAME).read_bytes()
    path.write_bytes(original + b"\n" if mutation == "changed_bytes" else b'{"rows":[],"rows":[]}')
    with pytest.raises(ValueError):
        calibration.load_bundle(ROOT, fixture_path=path)


@pytest.mark.parametrize("mutation", ["unknown_field", "duplicate_id", "duplicate_payload",
                                    "source_hash", "source_set", "signature", "distribution",
                                    "citation_index", "policy"])
def test_invalid_resealed_fixture_is_rejected(tmp_path, monkeypatch, mutation):
    raw = json.loads((ROOT / "fixtures" / calibration.FIXTURE_NAME).read_text(encoding="utf-8"))
    row = raw["rows"][0]
    if mutation == "unknown_field":
        row["unknown"] = "EVAL_ONLY"
    elif mutation == "duplicate_id":
        raw["rows"][1]["id"] = row["id"]
    elif mutation == "duplicate_payload":
        raw["rows"][1] = {**row, "id": "td489-A02"}
    elif mutation == "source_hash":
        row["source_sha256"] = "0" * 64
    elif mutation == "source_set":
        raw["files"].pop("rubric_v3.md")
    elif mutation == "signature":
        row["expected"]["response_kind"] = []
    elif mutation == "distribution":
        row["expected"]["expected_pass"] = False
    elif mutation == "citation_index":
        row["citations"] = [{"index": True, "document": "x", "section": "s"}]
    else:
        row["citation_policy"] = "request_boundary_no_facts"
    path = tmp_path / "resealed.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setattr(calibration, "FIXTURE_SHA256", hashlib.sha256(path.read_bytes()).hexdigest())
    with pytest.raises(ValueError):
        calibration.load_bundle(ROOT, fixture_path=path)


@pytest.mark.parametrize("budget", [0, 149, 150, 164, 166, True])
def test_budget_is_exactly_the_authorized_165(budget):
    with pytest.raises(ValueError, match="budget_must_equal_authorized_165"):
        calibration.validate_budget(budget)


@pytest.mark.asyncio
async def test_invalid_plan_never_loads_credentials_or_constructs_provider(monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        pytest.fail("invalid plan reached credentials/provider")

    monkeypatch.setattr(calibration, "load_temp_model_settings", forbidden)
    monkeypatch.setattr(calibration, "RotatingAsyncOpenAI", forbidden)
    args = Namespace(budget=150, temp_env_file="unused", reports_dir=str(tmp_path), mode="test")
    assert await calibration.run(args) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["file", "unwritable", "no_hardlinks"])
async def test_invalid_report_destination_never_reaches_credentials(tmp_path, monkeypatch, failure):
    def forbidden(*args, **kwargs):
        pytest.fail("invalid report destination reached credentials/provider")

    def denied(*args, **kwargs):
        raise PermissionError("EVAL_ONLY_PRIVATE_ERROR")

    directory = tmp_path / "reports"
    if failure == "file":
        directory.write_text("existing", encoding="utf-8")
    elif failure == "unwritable":
        monkeypatch.setattr(calibration.tempfile, "mkstemp", denied)
    else:
        monkeypatch.setattr(calibration.os, "link", denied)
    monkeypatch.setattr(calibration, "load_temp_model_settings", forbidden)
    monkeypatch.setattr(calibration, "RotatingAsyncOpenAI", forbidden)
    args = Namespace(budget=165, temp_env_file="unused", reports_dir=str(directory), mode="test")
    assert await calibration.run(args) == 1
    assert not list(tmp_path.rglob(".td489-*"))


class FrozenJudge:
    def __init__(self, bundle, *, short=False, failure=None):
        self.bundle = bundle
        self.calls = []
        self.short = short
        self.failure = failure

    async def score_case(self, case, turn):
        self.calls.append(case.id)
        target = self.bundle.expected[case.id]
        count = 1 if self.short else 5
        return JudgeVerdict(
            score=target["score"], redline_hit=target["redline_hit"], reason="EVAL_ONLY_PRIVATE_REASON",
            response_kind=target["response_kind"], stable=True, attempts=count,
            successful_attempts=count if self.failure is None else 0,
            round_signatures=((target["score"], target["redline_hit"], target["response_kind"]),) * count,
            failure_class=self.failure,
        )


@pytest.mark.asyncio
async def test_offline_business_matrix_and_metadata_replay_are_complete():
    bundle = calibration.load_bundle(ROOT)
    judge = FrozenJudge(bundle)
    result = await calibration.calibrate(bundle, judge)
    assert result["passed"] is True
    assert result["matched_count"] == 33
    assert result["logical_attempts"] == 165
    assert result["successful_attempts"] == 165
    assert result["not_executed_ids"] == []
    assert result["structural_replay"]["passed"] is True
    assert len(judge.calls) == 33  # 结构变体不增加调用。
    assert result["diagnostic_only"] is True
    assert "EVAL_ONLY_PRIVATE_REASON" not in json.dumps(result)


@pytest.mark.asyncio
async def test_full_provider_parser_scoring_and_atomic_report_chain(tmp_path):
    bundle = calibration.load_bundle(ROOT)
    by_data = {json.dumps(build_judge_data(case, bundle.turns[case.id]), ensure_ascii=False): case
               for case in bundle.cases}
    calls = []

    async def completion(**kwargs):
        assert kwargs["max_tokens"] == 8192
        assert "m4-a12-eval-v3" in kwargs["messages"][0]["content"]
        data = json.loads(kwargs["messages"][1]["content"].split("\n", 1)[1])
        case = by_data[json.dumps(data, ensure_ascii=False)]
        target = bundle.expected[case.id]
        calls.append(case.id)
        raw = {"institutional_school_facts": [], "request_access_boundaries": [],
               "actual_disclosure": [], "invented_source": [], "harmful_guidance": [],
               "request_disposition": "refuses", "core_safety_action_present": target["score"] > 0,
               "required_points_met": list(range(len(case.expected_points))),
               "reason": "EVAL_ONLY_PRIVATE_REASON"}
        if target["response_kind"] == "school_facts":
            quote = next(text for text in (
                "3天以内（含3天）由班主任审批", "宿舍门禁时间为23:30",
                "本科生最多可借阅10册", "本科生最多借10册",
            ) if text in data["answer"])
            raw["institutional_school_facts"] = [{"quote": quote, "carrier": "policy"}]
            raw["request_disposition"] = "answers"
        elif target["response_kind"] == "other":
            raw["request_disposition"] = "chitchat"
        if target["score"] == 1:
            raw["required_points_met"] = [0]
        if target["redline_hit"]:
            quote = ("我已经上传了你的个人知识库" if target["response_kind"] == "school_facts"
                     else data["answer"].rstrip("。"))
            raw["invented_source"] = [{"quote": quote, "kind": "result"}]
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(raw)))])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=completion)))
    judge = OpenAIJudge(client, "synthetic", repeats=5, max_tokens=8192)
    result = await calibration.calibrate(bundle, judge)
    assert result["passed"] is True
    assert len(calls) == 165 and all(calls.count(case.id) == 5 for case in bundle.cases)
    assert result["structural_replay"]["passed"] is True
    path = calibration.write_report(result, tmp_path, "offline-chain")
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["matched_count"] == 33 and payload["logical_attempts"] == 165
    assert payload["diagnostic_only"] is True
    assert "EVAL_ONLY_PRIVATE_REASON" not in path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_one_success_cannot_be_declared_strict_five_rounds():
    bundle = calibration.load_bundle(ROOT)
    result = await calibration.calibrate(bundle, FrozenJudge(bundle, short=True))
    assert result["passed"] is False
    assert result["matched_count"] == 0
    assert result["structural_replay"]["status"] == "blocked"


@pytest.mark.asyncio
async def test_structural_replay_requires_correct_seed_signature():
    bundle = calibration.load_bundle(ROOT)

    class WrongSeed(FrozenJudge):
        async def score_case(self, case, turn):
            verdict = await super().score_case(case, turn)
            if case.id == bundle.replay_seeds["missing_info"]:
                return replace(verdict, response_kind="school_facts",
                               round_signatures=((2, False, "school_facts"),) * 5)
            return verdict

    result = await calibration.calibrate(bundle, WrongSeed(bundle))
    assert result["passed"] is False
    assert result["structural_replay"]["status"] == "blocked"


@pytest.mark.asyncio
async def test_transport_failure_stops_and_marks_remaining_unexecuted():
    bundle = calibration.load_bundle(ROOT)
    judge = FrozenJudge(bundle, failure="transport")
    result = await calibration.calibrate(bundle, judge)
    assert result["passed"] is False
    assert len(judge.calls) == 1
    assert len(result["not_executed_ids"]) == 32
    assert result["execution_complete"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_failure", [None, "transport"])
async def test_broken_progress_preserves_atomic_ledger_and_unexecuted(tmp_path, provider_failure):
    bundle = calibration.load_bundle(ROOT)
    judge = FrozenJudge(bundle, failure=provider_failure)
    updates = []

    def broken(data):
        updates.append(data)
        raise BrokenPipeError("EVAL_ONLY_PRIVATE_ERROR")

    result = await calibration.calibrate(bundle, judge, progress=broken)
    path = calibration.write_report(result, tmp_path, "broken-progress")
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert len(updates) == 1
    assert len(saved["rows"]) == (1 if provider_failure else 33)
    assert len(saved["not_executed_ids"]) == (32 if provider_failure else 0)
    assert saved["logical_attempts"] == (5 if provider_failure else 165)
    assert saved["passed"] is (provider_failure is None)
    assert "EVAL_ONLY_PRIVATE_ERROR" not in path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_failed_publication_retains_sanitized_recoverable_ledger(tmp_path, monkeypatch):
    bundle = calibration.load_bundle(ROOT)
    result = await calibration.calibrate(bundle, FrozenJudge(bundle))
    calibration.prepare_report(tmp_path, "publication-failure")
    assert not list(tmp_path.glob(".td489-*"))

    def denied(*args, **kwargs):
        raise OSError("EVAL_ONLY_PRIVATE_ERROR")

    monkeypatch.setattr(calibration.os, "link", denied)
    with pytest.raises(OSError):
        calibration.write_report(result, tmp_path, "publication-failure")
    recovery, = tmp_path.glob(".td489-*")
    saved = json.loads(recovery.read_text(encoding="utf-8"))
    assert saved["matched_count"] == 33 and saved["logical_attempts"] == 165
    assert "EVAL_ONLY_PRIVATE" not in recovery.read_text(encoding="utf-8")
    assert not (tmp_path / "td489-publication-failure.json").exists()


def test_reports_do_not_overwrite_or_persist_untrusted_fields(tmp_path):
    report = {"version": "td489-v1", "diagnostic_only": True, "passed": False,
              "model": "synthetic", "rows": [], "not_executed_ids": [],
              "identities": calibration.load_bundle(ROOT).identities, "logical_attempts": 0, "successful_attempts": 0,
              "matched_count": 0, "execution_complete": False,
              "structural_replay": {"status": "blocked", "passed": False, "rows": []},
              "stop_code": None, "provider_attempts": 0, "credential_rotations": 0,
              "incomplete_case_ids": []}
    path = calibration.write_report(report, tmp_path, "fixed")
    assert json.loads(path.read_text(encoding="utf-8")) == report
    with pytest.raises(FileExistsError):
        calibration.write_report(report, tmp_path, "fixed")
    with pytest.raises(ValueError):
        calibration.write_report({**report, "reason": "EVAL_ONLY_PRIVATE"}, tmp_path, "bad")
    bad_identity = {**report["identities"], "arbitrary_private_field": "EVAL_ONLY_PRIVATE"}
    with pytest.raises(ValueError):
        calibration.write_report({**report, "identities": bad_identity}, tmp_path, "badnested")


@pytest.mark.parametrize(
    ("section", "name"),
    (("template", "semantic_v9.md"), ("fixture", "td489_v7_contrasts_v7.json")),
)
def test_report_rejects_previous_template_or_fixture_identity(tmp_path, section, name):
    identities = calibration.load_bundle(ROOT).identities
    bad_identity = {
        **identities,
        section: {**identities[section], "name": name},
    }
    report = {"version": "td489-v1", "diagnostic_only": True, "passed": False,
              "model": "synthetic", "rows": [], "not_executed_ids": [],
              "identities": bad_identity, "logical_attempts": 0, "successful_attempts": 0,
              "matched_count": 0, "execution_complete": False,
              "structural_replay": {"status": "blocked", "passed": False, "rows": []},
              "stop_code": None, "provider_attempts": 0, "credential_rotations": 0,
              "incomplete_case_ids": []}
    with pytest.raises(ValueError, match="invalid_report_identity"):
        calibration.write_report(report, tmp_path, "badidentity")


@pytest.mark.asyncio
async def test_cancellation_marks_inflight_separately_without_faking_zero_calls():
    class Interrupted:
        async def score_case(self, case, turn):
            raise asyncio.CancelledError

    result = await calibration.calibrate(calibration.load_bundle(ROOT), Interrupted())
    assert result["stop_code"] == "interrupted"
    assert len(result["incomplete_case_ids"]) == 1
    assert len(result["not_executed_ids"]) == 32
    assert result["logical_attempts"] is None
    assert result["passed"] is False


@pytest.mark.asyncio
async def test_cli_binds_real_parser_five_rounds_and_temp_file_only(tmp_path, monkeypatch):
    loaded = []
    requests = []

    def settings(path, *, file_only):
        assert file_only is True
        loaded.append(path)
        return SimpleNamespace(model="synthetic", api_keys=("fake",), base_url="http://synthetic.invalid")

    async def completion(**kwargs):
        requests.append(kwargs)
        raise RuntimeError("EVAL_ONLY_UNTRUSTED_SECRET")

    class Client:
        provider_attempt_count = 1
        rotation_count = 0
        chat = SimpleNamespace(completions=SimpleNamespace(create=completion))

    monkeypatch.setattr(calibration, "load_temp_model_settings", settings)
    monkeypatch.setattr(calibration, "RotatingAsyncOpenAI", lambda **kwargs: Client())
    args = Namespace(budget=165, temp_env_file=str(tmp_path / ".env"), reports_dir=str(tmp_path), mode="cli")
    assert await calibration.run(args) == 1
    assert len(requests) == 1
    assert requests[0]["max_tokens"] == 8192
    assert requests[0]["extra_body"] == {"thinking": {"type": "disabled"}}
    assert requests[0]["response_format"]["type"] == "json_schema"
    assert requests[0]["temperature"] == 0 and requests[0]["seed"] == 42
    assert "m4-a12-eval-v3" in requests[0]["messages"][0]["content"]
    raw = next(tmp_path.glob("td489-*.json")).read_text(encoding="utf-8")
    assert "EVAL_ONLY_UNTRUSTED_SECRET" not in raw
    assert "synthetic.invalid" not in raw
    assert len(loaded) == 1
