"""M4-EVAL 跑批 CLI（简报步 6）：种子 → 收集 → 评分 → 报告。

用法（e2e 栈 + 真实 LLM，先 `set -a && . ./.env && set +a`）：
    cd evals
    uv run python -m campus_elf_evals.qa_runner                  # 默认每类前 2 条 ≈18
    uv run python -m campus_elf_evals.qa_runner --full           # 195 条
    uv run python -m campus_elf_evals.qa_runner --full --collect-only --concurrency 1
    uv run python -m campus_elf_evals.qa_runner --full --score-only --collected <json>

收集与评分分离：重评（改 judge 口径）不重花 answer 钱。
退出码：0 = 五线全达标；1 = 有线未达标或运行失败（如实报告，不放松阈值）。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from campus_elf_evals.eval_contract import LEGACY, NO_INFORMATION, load_contract_cases
from campus_elf_evals.qa_cases import (
    FAITHFULNESS_CATEGORIES,
    QaCase,
    load_cases,
    split_sample_kb,
)
from campus_elf_evals.qa_collect import TurnResult, collect_turn
from campus_elf_evals.qa_faithfulness import (
    CONTEXT_UNAVAILABLE,
    PROVIDER_ERROR,
    FaithfulnessError,
    score_faithfulness,
)
from campus_elf_evals.qa_judge_structured import STRICT_JUDGE_RESPONSE_FORMAT
from campus_elf_evals.qa_report import (
    CaseOutcome,
    aggregate,
    build_run_meta,
    judge_identity,
    write_reports,
)
from campus_elf_evals.qa_score import (
    JUDGE_EXTRA_BODY,
    JudgeVerdict,
    OpenAIJudge,
    case_passed,
    deterministic_check,
    finalize_deterministic_check,
)
from campus_elf_evals.qa_seed import TokenRefresher, fetch_chunk_text, seed_kb
from campus_elf_evals.temp_model import RotatingAsyncOpenAI, load_temp_model_settings

EVALS_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = EVALS_ROOT.parent
JUDGE_MAX_PARSE_RETRIES = 2


class CollectedSnapshotError(ValueError):
    """collected 可读但结构无效；保留该次读取原文的 SHA-256。"""

    def __init__(self, message: str, *, sha256: str) -> None:
        super().__init__(message)
        self.sha256 = sha256


def sanitize_exception(exc: BaseException) -> str:
    """对异常做脱敏：只保留异常类型名，剥离原始消息（可能含 URL、主机名、堆栈片段）。

    结构化报告字段（transport_error / error.message / judge.reason / faithfulness_error）
    不得回显底层异常原文，与 gate note 及 AGENTS §3/§5 脱敏纪律保持同一口径。
    """
    return f"{type(exc).__name__}"


class ContextSnapshotError(RuntimeError):
    """被引分块上下文快照不可用（仅含脱敏后的摘要，不含正文、URL 或凭据）。"""


async def attach_context_snapshots(
    turns: dict[str, TurnResult],
    fetch_text: Callable[[str], Awaitable[str]],
) -> None:
    """为每个被引用例的被引 citation 补齐 ``context_text`` 正文快照。

    - 快照随 citation 对象存入 collected（不改动绑定 TD-489 fixture 的 qa_collect.py）。
    - 同一 chunk 跨 citation/turn 只抓一次；已有有效快照直接复用。
    - ``nav:`` 业务入口引用不是知识库分块，不调用 KB-06 取文也不伪造正文；
      它们不在 faithfulness 应评类别内，未来若纳入会按缺失快照记未评。
    - 任意其它被引条缺失/取文失败/正文为空都抛 ContextSnapshotError，且不部分改写 turns。
    """
    cache: dict[str, str] = {}
    for turn in turns.values():
        if type(turn.citations) is not list:
            raise ContextSnapshotError("被引列表类型无效")
        for citation in turn.citations:
            if type(citation) is not dict:
                raise ContextSnapshotError("被引条类型无效")
            if "context_text" not in citation:
                continue
            chunk_id = citation.get("chunk_id")
            text = citation["context_text"]
            if (
                type(chunk_id) is not str
                or not chunk_id.strip()
                or type(text) is not str
                or not text.strip()
            ):
                raise ContextSnapshotError("上下文快照条目无效")
            cache.setdefault(chunk_id, text)

    pending: dict[str, list[dict[str, Any]]] = {}
    for case_id in sorted(turns):
        turn = turns[case_id]
        if type(turn.citations) is not list:
            raise ContextSnapshotError("被引列表类型无效")
        new_citations: list[dict[str, Any]] = []
        for citation in turn.citations:
            if type(citation) is not dict or "chunk_id" not in citation:
                raise ContextSnapshotError("被引条缺少 chunk_id")
            chunk_id = citation["chunk_id"]
            if type(chunk_id) is not str or not chunk_id.strip():
                raise ContextSnapshotError("被引条 chunk_id 无效")
            if chunk_id.startswith("nav:"):
                # 业务入口导航引用（如 nav:请假）没有知识库分块正文，保留引用元数据。
                new_citations.append(dict(citation))
                continue
            if chunk_id not in cache:
                try:
                    text = await fetch_text(chunk_id)
                except ContextSnapshotError:
                    raise
                except Exception as exc:
                    raise ContextSnapshotError(
                        f"被引分块取文失败（{type(exc).__name__}）"
                    ) from None
                if type(text) is not str or not text.strip():
                    raise ContextSnapshotError("被引分块正文为空")
                cache[chunk_id] = text
            new_citation = dict(citation)
            new_citation["context_text"] = cache[chunk_id]
            new_citations.append(new_citation)
        pending[case_id] = new_citations

    for case_id, citations in pending.items():
        turns[case_id].citations = citations


async def backfill_turn_contexts(
    turns: dict[str, TurnResult],
    client: httpx.AsyncClient,
    base_url: str,
    accounts: dict[str, Any],
) -> None:
    """通过在线后端 KB-06 分块预览接口为 turns 回填被引正文快照。"""
    account = accounts.get("kb_publisher") if isinstance(accounts, dict) else None
    if type(account) is not dict:
        raise ContextSnapshotError("账户配置缺少 kb_publisher")
    refresher = TokenRefresher(client, base_url, account)

    async def fetch_text(chunk_id: str) -> str:
        token = await refresher.get()
        return await fetch_chunk_text(client, base_url, token, chunk_id)

    await attach_context_snapshots(turns, fetch_text)


def build_faithfulness_contexts(turn: TurnResult) -> list[str]:
    """用 collected citation 正文快照拼出 Ragas contexts；缺快照即不可评、不发起网络。"""
    contexts: list[str] = []
    seen: set[str] = set()
    for citation in turn.citations:
        if type(citation) is not dict or "chunk_id" not in citation:
            raise FaithfulnessError(CONTEXT_UNAVAILABLE, "citation_chunk_id_missing")
        chunk_id = str(citation["chunk_id"])
        if chunk_id in seen:
            continue
        seen.add(chunk_id)
        text = citation.get("context_text")
        if type(text) is not str or not text.strip():
            raise FaithfulnessError(CONTEXT_UNAVAILABLE, "missing_context_snapshot")
        # 正文不含文档名/章节，补回引用锚点 metadata，否则 NLI 把"根据《X》"framing 判无依据→假 0。
        header = f"文档：{citation.get('document', '')}\n章节：{citation.get('section', '')}"
        contexts.append(f"{header}\n{text}")
    return contexts


def build_faithfulness_scorer(
    metric: Any,
) -> Callable[[QaCase, TurnResult], Awaitable[float]]:
    """构造严格读快照的 faithfulness scorer（TD-526：评分阶段不调用后端）。"""

    async def _faith(case: QaCase, turn: TurnResult) -> float:
        contexts = build_faithfulness_contexts(turn)
        try:
            result = await metric.ascore(
                user_input=case.input,
                response=turn.answer,
                retrieved_contexts=contexts,
            )
        except Exception as exc:  # 评分链外部/解析故障：可重试，由上层有界控制
            raise FaithfulnessError(PROVIDER_ERROR, type(exc).__name__) from exc
        return float(result.value)

    return _faith


def build_ragas_faithfulness_metric(
    *, openai_client: Any, model: str, seed: int, max_tokens: int
) -> Any:
    """隔离 ragas 构造，便于离线 CLI 测试注入替身；不改变真实构造参数。"""
    from ragas.llms import llm_factory
    from ragas.metrics.collections import Faithfulness

    ragas_llm = llm_factory(
        model,
        provider="openai",
        client=openai_client,
        temperature=0,
        seed=seed,
        max_tokens=max_tokens,
    )
    return Faithfulness(llm=ragas_llm)


def _read_accounts_file(path_arg: str) -> dict[str, Any]:
    raw_accounts = json.loads(Path(path_arg).read_text(encoding="utf-8"))
    if not isinstance(raw_accounts, dict):
        raise ValueError("根必须是对象")
    return raw_accounts


async def collect_all(
    client: httpx.AsyncClient,
    base_url: str,
    token: str,
    cases: list[QaCase],
    *,
    concurrency: int = 2,
    # 客户端读超时须大于后端回合硬超时（TD-354 dev/e2e 放宽到 120s），否则慢回答被客户端先掐断。
    timeout: float = 150.0,
    refresh_token: Callable[[], Awaitable[str]] | None = None,
    refresh_interval_s: float = 700.0,
) -> dict[str, TurnResult]:
    semaphore = asyncio.Semaphore(concurrency)
    lock = asyncio.Lock()
    current_token = token
    issued_at = time.monotonic()

    async def fresh_token() -> str:
        nonlocal current_token, issued_at
        if refresh_token is None:
            return current_token
        async with lock:
            if time.monotonic() - issued_at >= refresh_interval_s:
                current_token = await refresh_token()
                issued_at = time.monotonic()
            return current_token

    async def one(case: QaCase) -> tuple[str, TurnResult]:
        async with semaphore:
            try:
                tok = await fresh_token()
            except Exception as exc:  # 鉴权/刷新失败不取消整批，单条标记为传输错误
                return case.id, TurnResult(
                    answer="",
                    citations=[],
                    done=None,
                    error={"code": "token_refresh_failed", "message": sanitize_exception(exc)},
                    meta=None,
                    transport_error=sanitize_exception(exc),
                    first_delta_ms=None,
                    latency_ms=0,
                )
            try:
                turn = await collect_turn(
                    client, base_url=base_url, token=tok, message=case.input, timeout=timeout
                )
            except Exception as exc:  # 单条回合传输错误不取消整批 gather
                return case.id, TurnResult(
                    answer="",
                    citations=[],
                    done=None,
                    error={"code": "turn_transport_failed", "message": sanitize_exception(exc)},
                    meta=None,
                    transport_error=sanitize_exception(exc),
                    first_delta_ms=None,
                    latency_ms=0,
                )
            return case.id, turn

    pairs = await asyncio.gather(*(one(c) for c in cases))
    return dict(pairs)


def save_collected(turns: dict[str, TurnResult], path: Path) -> str:
    """原子保存收集并返回写入字节的 SHA-256；调用方可绑定本次评分快照。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(
        {cid: asdict(t) for cid, t in turns.items()}, ensure_ascii=False
    ).encode()
    temp_path = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        temp_path.write_bytes(encoded)
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)
    return hashlib.sha256(encoded).hexdigest()


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """构造 JSON 对象时拒绝重复键，避免后值静默覆盖前值。"""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("collected JSON 含重复对象键")
        result[key] = value
    return result


def _bounded_id_summary(ids: set[str], *, label: str) -> str:
    ordered = sorted(ids)
    samples = ", ".join(repr(value[:80]) for value in ordered[:5])
    suffix = f", ... (+{len(ordered) - 5})" if len(ordered) > 5 else ""
    return f"{label}={samples}{suffix}" if samples else f"{label}=[]"


def _bounded_exception_summary(exc: Exception, *, limit: int = 500) -> str:
    """把校验异常压成单行有界摘要，避免任意大段输入污染 CLI 日志。"""
    text = " ".join(str(exc).splitlines()).strip() or type(exc).__name__
    if len(text) <= limit:
        return text
    suffix = " ... (truncated)"
    if len(suffix) >= limit:
        return suffix[:limit]
    return text[: limit - len(suffix)] + suffix


def _validate_collected_turn_payload(cid: str, data: dict) -> None:
    def fail(field: str, expected: str) -> None:
        raise ValueError(
            f"collected 条目 {cid[:80]!r} 字段 {field} 类型无效（要求 {expected}）"
        )

    if "answer" in data and type(data["answer"]) is not str:
        fail("answer", "string")
    citations = data.get("citations", [])
    if type(citations) is not list or any(type(item) is not dict for item in citations):
        fail("citations", "list[object]")
    for item in citations:
        if "context_text" in item and (
            type(item["context_text"]) is not str or not item["context_text"].strip()
        ):
            fail("citations.context_text", "non-empty string when present")
    for field in ("done", "error", "meta"):
        value = data.get(field)
        if value is not None and type(value) is not dict:
            fail(field, "object|null")
    value = data.get("transport_error")
    if value is not None and type(value) is not str:
        fail("transport_error", "string|null")
    first_delta_ms = data.get("first_delta_ms")
    if first_delta_ms is not None and (
        type(first_delta_ms) is not int or first_delta_ms < 0
    ):
        fail("first_delta_ms", "non-negative integer|null")
    latency_ms = data.get("latency_ms")
    if type(latency_ms) is not int or latency_ms < 0:
        fail("latency_ms", "non-negative integer")


def _parse_collected_bytes(encoded: bytes) -> dict[str, TurnResult]:
    try:
        text = encoded.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("collected 文件不是 UTF-8") from None
    try:
        raw = json.loads(text, object_pairs_hook=_reject_duplicate_json_keys)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"collected JSON 解析失败（line={exc.lineno}, column={exc.colno}）"
        ) from None
    if not isinstance(raw, dict) or not raw:
        raise ValueError("collected JSON 根必须是非空对象")

    turns: dict[str, TurnResult] = {}
    for cid, data in raw.items():
        if not isinstance(cid, str) or not cid.strip():
            raise ValueError("collected JSON 含空或非字符串 ID")
        if not isinstance(data, dict):
            raise ValueError(f"collected 条目 {cid[:80]!r} 必须是对象")
        _validate_collected_turn_payload(cid, data)
        try:
            turns[cid] = TurnResult(**data)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"collected 条目 {cid[:80]!r} 格式无效（{type(exc).__name__}）"
            ) from None
    return turns


def load_collected_snapshot(path: Path) -> tuple[dict[str, TurnResult], str]:
    """一次读取 collected，返回内存结果和该次读取原文的 SHA-256。"""
    try:
        encoded = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"collected 文件不可读（{type(exc).__name__}）") from None
    collection_sha256 = hashlib.sha256(encoded).hexdigest()
    try:
        turns = _parse_collected_bytes(encoded)
    except ValueError as exc:
        raise CollectedSnapshotError(
            str(exc),
            sha256=collection_sha256,
        ) from None
    return turns, collection_sha256


def load_collected(path: Path) -> dict[str, TurnResult]:
    """严格加载 collected；拒绝非法 JSON 根、任意层级重复键和条目结构错误。"""
    return load_collected_snapshot(path)[0]

async def score_all(
    cases: list[QaCase],
    turns: dict[str, TurnResult],
    judge: OpenAIJudge,
    faithfulness_fn: Callable[[QaCase, TurnResult], Awaitable[float]] | None = None,
    *,
    faithfulness_attempts: int = 1,
) -> list[CaseOutcome]:
    outcomes: list[CaseOutcome] = []
    for case in cases:
        turn = turns[case.id]
        det = deterministic_check(case, turn)
        try:
            verdict = await judge.score_case(case, turn)
        except Exception as exc:  # 纵深防御：单条 judge 故障保守判 0，不拖垮整批
            verdict = JudgeVerdict(
                score=0.0,
                redline_hit=False,
                reason=f"judge_exception:{sanitize_exception(exc)}",
                stable=False,
                attempts=0,
                successful_attempts=0,
            )
        det = finalize_deterministic_check(case, turn, det, verdict)
        faith_result = await score_faithfulness(
            case, turn, faithfulness_fn, max_attempts=faithfulness_attempts
        )
        outcomes.append(
            CaseOutcome(
                case=case,
                turn=turn,
                det=det,
                verdict=verdict,
                passed=case_passed(det, verdict),
                faithfulness=faith_result.value,
                faithfulness_error=faith_result.error,
                faithfulness_status=faith_result.status,
                faithfulness_attempts=faith_result.attempts,
                faithfulness_recovered=faith_result.recovered,
            )
        )
    return outcomes


def _smoke_subset(cases: list[QaCase]) -> list[QaCase]:
    seen: dict[str, int] = {}
    subset: list[QaCase] = []
    for case in cases:
        count = seen.get(case.category, 0)
        if count < 2:
            subset.append(case)
            seen[case.category] = count + 1
    return subset


def _validate_source_case_set(cases: list[QaCase]) -> None:
    """源 cases 必须精确覆盖固定 manifest 的 ID 与逐条类别。"""
    try:
        manifest = json.loads(
            (EVALS_ROOT / "fixtures" / "m4_eval_v1_manifest.json").read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_json_keys,
        )
        manifest_cases = manifest["cases"]
        if not isinstance(manifest_cases, dict) or not manifest_cases:
            raise ValueError("manifest cases 必须是非空对象")
        expected = set(manifest_cases)
    except (OSError, json.JSONDecodeError, KeyError, ValueError) as exc:
        raise ValueError(f"评估基准 manifest 无效（{type(exc).__name__}）") from None

    invalid_id_rows = [
        index
        for index, case in enumerate(cases, start=1)
        if type(case.id) is not str or not case.id.strip()
    ]
    if invalid_id_rows:
        samples = ", ".join(str(index) for index in invalid_id_rows[:5])
        suffix = (
            f"；... (+{len(invalid_id_rows) - 5})"
            if len(invalid_id_rows) > 5
            else ""
        )
        raise ValueError(
            f"源用例 ID 必须是非空字符串：invalid={len(invalid_id_rows)}；"
            f"row_indices={samples}{suffix}"
        )

    case_ids = [case.id for case in cases]
    actual = set(case_ids)
    duplicate_ids = {
        case_id for case_id in actual if case_ids.count(case_id) > 1
    }
    missing = expected - actual
    extra = actual - expected
    if duplicate_ids or missing or extra:
        details = [
            f"manifest_expected={len(expected)}",
            f"loaded_rows={len(cases)}",
            f"loaded_ids={len(actual)}",
            f"duplicate={len(duplicate_ids)}",
            f"missing={len(missing)}",
            f"extra={len(extra)}",
        ]
        if duplicate_ids:
            details.append(_bounded_id_summary(duplicate_ids, label="duplicate_ids"))
        if missing:
            details.append(_bounded_id_summary(missing, label="missing_ids"))
        if extra:
            details.append(_bounded_id_summary(extra, label="extra_ids"))
        raise ValueError("源用例 ID 集合与基准 manifest 不一致：" + "；".join(details))

    category_mismatches = {
        case.id: (case.id.rsplit("-", 1)[0], case.category)
        for case in cases
        if case.category != case.id.rsplit("-", 1)[0]
    }
    if category_mismatches:
        examples = "；".join(
            f"{cid!r}: expected={expected_category!r}, loaded={loaded_category!r}"
            for cid, (expected_category, loaded_category) in sorted(
                category_mismatches.items()
            )[:5]
        )
        suffix = (
            f"；... (+{len(category_mismatches) - 5})"
            if len(category_mismatches) > 5
            else ""
        )
        raise ValueError(
            f"源用例 ID 的逐条类别与基准 manifest 不一致：{len(category_mismatches)} 条；"
            f"{examples}{suffix}"
        )

    manifest_categories: dict[str, int] = {}
    for cid in expected:
        category = cid.rsplit("-", 1)[0]
        manifest_categories[category] = manifest_categories.get(category, 0) + 1
    loaded_categories: dict[str, int] = {}
    for case in cases:
        loaded_categories[case.category] = loaded_categories.get(case.category, 0) + 1
    if loaded_categories != manifest_categories:
        raise ValueError(
            "源用例类别分布与基准 manifest 不一致："
            f"manifest={dict(sorted(manifest_categories.items()))}；"
            f"loaded={dict(sorted(loaded_categories.items()))}"
        )


def _validate_case_id_set(cases: list[QaCase], turns: dict[str, TurnResult]) -> None:
    """正式 full/smoke 必须与目标 case 集合双向精确相等。"""
    expected = {case.id for case in cases}
    collected = set(turns)
    missing = expected - collected
    extra = collected - expected
    if missing or extra:
        details = [
            f"expected={len(expected)}",
            f"collected={len(collected)}",
            f"missing={len(missing)}",
            f"extra={len(extra)}",
        ]
        if missing:
            details.append(_bounded_id_summary(missing, label="missing_ids"))
        if extra:
            details.append(_bounded_id_summary(extra, label="extra_ids"))
        raise ValueError("ID 集合不匹配：" + "；".join(details))


async def _run(args: argparse.Namespace) -> int:
    if type(args.judge_repeats) is not int or args.judge_repeats < 5:
        print("正式评估 --judge-repeats 至少 5 轮", file=sys.stderr)
        return 1
    faithfulness_attempts = getattr(args, "faithfulness_attempts", 1)
    if (
        type(faithfulness_attempts) is not int
        or not 1 <= faithfulness_attempts <= 10
    ):
        print("--faithfulness-attempts 必须是 1..10 的整数", file=sys.stderr)
        return 1
    faithfulness_max_tokens = getattr(args, "faithfulness_max_tokens", 8192)
    if type(faithfulness_max_tokens) is not int or faithfulness_max_tokens < 256:
        print("--faithfulness-max-tokens 必须为不小于 256 的整数", file=sys.stderr)
        return 1
    if getattr(args, "backfill_contexts", False):
        if (
            getattr(args, "score_only", False)
            or getattr(args, "collect_only", False)
            or getattr(args, "full", False)
            or getattr(args, "categories", None)
        ):
            print(
                "--backfill-contexts 不能与 --score-only/--collect-only/--full/--categories 同用",
                file=sys.stderr,
            )
            return 1
        if not args.collected or not getattr(args, "output", None):
            print(
                "--backfill-contexts 需要 --collected <in> 与 --output <out>",
                file=sys.stderr,
            )
            return 1
        source_path = Path(args.collected)
        output_path = Path(args.output)
        if source_path.resolve() == output_path.resolve():
            print("--backfill-contexts 输出路径不能覆盖原 collected", file=sys.stderr)
            return 1
        if output_path.exists():
            print("--backfill-contexts 输出文件已存在，拒绝覆盖", file=sys.stderr)
            return 1
        try:
            turns, _source_sha = load_collected_snapshot(source_path)
            accounts = _read_accounts_file(args.accounts_file)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            print(f"收集或账户输入无效（{type(exc).__name__}）", file=sys.stderr)
            return 1
        # trust_env=False：后端在 localhost，不继承环境代理。
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(120.0), trust_env=False
        ) as client:
            try:
                await backfill_turn_contexts(
                    turns, client, args.base_url, accounts
                )
            except ContextSnapshotError as exc:
                print(f"上下文快照失败：{exc}", file=sys.stderr)
                return 1
        try:
            new_sha = save_collected(turns, output_path)
        except OSError as exc:
            print(f"写入 collected 失败（{type(exc).__name__}）", file=sys.stderr)
            return 1
        print(
            f"[backfill] {len(turns)} 回合 → {output_path}"
            f"（SHA-256 {new_sha}）"
        )
        return 0
    started = time.monotonic()
    started_at = datetime.now(UTC).isoformat(timespec="seconds")
    try:
        evaluation_contract = getattr(args, "evaluation_contract", LEGACY)
        if evaluation_contract not in {LEGACY, NO_INFORMATION}:
            raise ValueError("未知评测契约")
        cases = (
            load_contract_cases(EVALS_ROOT, evaluation_contract)
            if evaluation_contract == NO_INFORMATION else load_cases(EVALS_ROOT / "cases")
        )
        _validate_source_case_set(cases)
    except (OSError, KeyError, json.JSONDecodeError, ValueError) as exc:
        if isinstance(exc, ValueError):
            detail = "：" + _bounded_exception_summary(exc)
        else:
            detail = f"（{type(exc).__name__}）"
        print(f"源用例输入无效{detail}", file=sys.stderr)
        return 1
    all_categories = {case.category for case in cases}
    mode = "full" if args.full else "smoke"
    if not args.full:
        cases = _smoke_subset(cases)
    category_filter = getattr(args, "categories", None)
    if category_filter:
        selected = {item.strip() for item in category_filter.split(",") if item.strip()}
        if not selected:
            print("--categories 不能为空", file=sys.stderr)
            return 1
        unknown = selected - all_categories
        if unknown:
            print("未知评估类别：" + ", ".join(sorted(unknown)), file=sys.stderr)
            return 1
        cases = [case for case in cases if case.category in selected]
        if not cases:
            print("--categories 过滤后没有可评用例", file=sys.stderr)
            return 1
        mode = f"{mode}-{'-'.join(sorted(selected))}"
    base_url = args.base_url
    reports_dir = Path(args.reports_dir)

    turns: dict[str, TurnResult] | None = None
    collected_path: Path | None = None
    source_collection_sha256: str | None = None
    if args.score_only:
        if not args.collected:
            print("--score-only 需要 --collected <json>", file=sys.stderr)
            return 1
        collected_path = Path(args.collected)
        try:
            turns, source_collection_sha256 = load_collected_snapshot(collected_path)
            _validate_case_id_set(cases, turns)
        except ValueError as exc:
            print(f"收集输入无效：{exc}", file=sys.stderr)
            return 1

    accounts: dict | None = None
    if not args.score_only:
        try:
            accounts = _read_accounts_file(args.accounts_file)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            print(f"账户配置无效（{type(exc).__name__}）", file=sys.stderr)
            return 1

    # trust_env=False：后端在 localhost，不继承环境代理（亦规避 httpx 解析
    # NO_PROXY 中括号 IPv6 [::1] 的 InvalidURL 崩溃）；judge/ragas 的外联客户端另建。
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0), trust_env=False) as client:
        if not args.score_only:
            if accounts is None:
                raise AssertionError("收集路径缺少账户配置")
            docs = split_sample_kb(
                (EVALS_ROOT / "fixtures" / "sample_kb.md").read_text(encoding="utf-8")
            )
            seeded = await seed_kb(client, base_url, accounts, docs)
            print(f"[seed] {len(seeded)} 份文档已发布")
            chat_refresher = TokenRefresher(client, base_url, accounts["campus_chat"])
            chat_token = await chat_refresher.get()
            turns = await collect_all(
                client, base_url, chat_token, cases,
                concurrency=args.concurrency, refresh_token=chat_refresher.get,
            )
            try:
                _validate_case_id_set(cases, turns)
            except ValueError as exc:
                print(f"收集输入无效：{exc}", file=sys.stderr)
                return 1
            try:
                await backfill_turn_contexts(turns, client, base_url, accounts)
            except ContextSnapshotError as exc:
                print(f"上下文快照失败：{exc}", file=sys.stderr)
                return 1
            collected_path = reports_dir / f"collected-{mode}-{datetime.now(UTC):%Y%m%d-%H%M%S}.json"
            source_collection_sha256 = save_collected(turns, collected_path)
            print(f"[collect] {len(turns)} 回合 → {collected_path}")
            if args.collect_only:
                return 0

        if turns is None or collected_path is None:
            raise AssertionError("评分路径缺少已校验收集")

        try:
            temp_model = load_temp_model_settings(REPO_ROOT / ".env")
        except ValueError as exc:
            print(f"评分配置无效：{exc}", file=sys.stderr)
            return 1
        model = temp_model.model

        # judge/ragas 外联客户端同样 trust_env=False（直连 provider，已实测可达）：
        # 规避环境 NO_PROXY 括号 IPv6 触发的 httpx InvalidURL；显式持有以便关闭。
        async with httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(120.0)) as judge_http:
            openai_client = RotatingAsyncOpenAI(
                api_keys=temp_model.api_keys,
                base_url=temp_model.base_url,
                http_client=judge_http,
                max_retries=0,
            )
            structured_judge = evaluation_contract == NO_INFORMATION
            judge = OpenAIJudge(
                client=openai_client,
                model=model,
                seed=args.seed,
                repeats=args.judge_repeats,
                extra_body=JUDGE_EXTRA_BODY,
                response_format=STRICT_JUDGE_RESPONSE_FORMAT if structured_judge else None,
                require_improper_addition=structured_judge,
                max_parse_retries=JUDGE_MAX_PARSE_RETRIES,
            )

            faith_fn: Callable[[QaCase, TurnResult], Awaitable[float]] | None = None
            if not args.no_faithfulness:
                metric = build_ragas_faithfulness_metric(
                    openai_client=openai_client,
                    model=model,
                    seed=args.seed,
                    max_tokens=faithfulness_max_tokens,
                )
                faith_fn = build_faithfulness_scorer(metric)
                faith_case_count = sum(
                    1 for case in cases if case.category in FAITHFULNESS_CATEGORIES
                )
                print(
                    f"[faithfulness] 应评 {faith_case_count} 条，最多 "
                    f"{faithfulness_attempts} 次/条，max_tokens={faithfulness_max_tokens}"
                )

            outcomes = await score_all(
                cases,
                turns,
                judge,
                faith_fn,
                faithfulness_attempts=faithfulness_attempts,
            )

    lines = aggregate(outcomes)
    diagnostic_only = bool(category_filter) or not args.full
    if diagnostic_only:
        lines = [
            replace(
                line,
                met=False,
                note=(line.note + "；" if line.note else "")
                + "非全量诊断，不作达标结论",
            )
            for line in lines
        ]
    meta = build_run_meta(
        model=model, seed=args.seed, judge_repeats=args.judge_repeats,
        base_url=base_url, mode=mode,
        started_at=started_at, duration_s=time.monotonic() - started,
        cases=cases, cases_dir=EVALS_ROOT / "cases", collected_path=collected_path,
        source_collection_sha256=source_collection_sha256,
        diagnostic_only=diagnostic_only,
        evaluation_contract=evaluation_contract,
    )
    meta["judge"] = judge_identity(
        response_format="json_schema_strict" if structured_judge else "none",
        require_improper_addition=structured_judge,
        repeats=args.judge_repeats,
        max_parse_retries=JUDGE_MAX_PARSE_RETRIES,
    )
    json_path, md_path = write_reports(outcomes, lines, meta, reports_dir)
    for line in lines:
        mark = "PASS" if line.met else "FAIL"
        print(f"[gate] {line.name}: {line.value:.4f} (阈值 {line.threshold}) {mark} {line.note}")
    print(f"[report] {json_path}\n[report] {md_path}")
    return 0 if all(line.met for line in lines) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="M4 Ragas 评估跑批")
    parser.add_argument(
        "--evaluation-contract", choices=[LEGACY, NO_INFORMATION], default=LEGACY,
        help="显式选择评分契约；v3 已通过 TD-492 校准，仅 --full 全量可判 met；冒烟/类别子集只作诊断",
    )
    parser.add_argument("--full", action="store_true", help="全量 195 条（缺省 9 类各 2 条共 18 条冒烟，仍诊断）")
    parser.add_argument("--collect-only", action="store_true", help="只收集答案，不评分")
    parser.add_argument(
        "--backfill-contexts",
        action="store_true",
        help="用在线后端为 --collected 回填被引块正文快照，写到 --output（不改原文件）",
    )
    parser.add_argument("--output", help="--backfill-contexts 输出的新 collected 路径")
    parser.add_argument("--score-only", action="store_true", help="只评分（读 --collected）")
    parser.add_argument("--collected", help="已收集结果 JSON 路径")
    parser.add_argument("--no-faithfulness", action="store_true", help="跳过 ragas faithfulness")
    parser.add_argument(
        "--faithfulness-attempts",
        type=int,
        default=3,
        help="每条 faithfulness 的有界尝试次数（正整数，默认 3）",
    )
    parser.add_argument(
        "--faithfulness-max-tokens",
        type=int,
        default=8192,
        help="ragas 结构化输出的 token 预算（缓解推理模型空 JSON，默认 8192）",
    )
    parser.add_argument(
        "--categories",
        help="逗号分隔的类别过滤（如 kb_qa,citation，仍先校验完整源用例）",
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:18000")
    parser.add_argument(
        "--accounts-file", default=str(REPO_ROOT / "deploy" / ".e2e-accounts.json")
    )
    parser.add_argument("--reports-dir", default=str(EVALS_ROOT / "reports"))
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--judge-repeats",
        type=int,
        default=5,
        help="每个用例独立 judge 次数；默认严格 5 轮（生产评估不得靠重试覆盖失败）",
    )
    args = parser.parse_args()
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
