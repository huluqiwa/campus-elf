"""显式版本化评测预期；旧输入与引用锚点不可由覆盖文件更改（TD-488）。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from campus_elf_evals.qa_cases import QaCase, load_cases

LEGACY = "m4-a12-eval-v2"
NO_INFORMATION = "m4-a12-eval-v3"
BOUNDARY_POLICY = "request_boundary_no_facts"
OVERLAY_NAME = "td488_no_information_v3.json"
_PATCH_FIELDS = frozenset({"id", "source_sha256", "reason", "expected_points", "rubric",
                           "citation_policy"})


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("评测契约存在重复 JSON 字段")
        result[key] = value
    return result


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)


def row_sha256(row: dict) -> str:
    return hashlib.sha256(json.dumps(row, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def template_for(version: str) -> Path:
    names = {LEGACY: "semantic_v2.md", NO_INFORMATION: "semantic_v7.md"}
    if version not in names:
        raise ValueError("未知评测契约")
    return Path(__file__).parent / "judge_prompts" / names[version]


def load_contract_cases(
    evals_root: Path, version: str, *, overlay_path: Path | None = None,
) -> list[QaCase]:
    template_for(version)
    cases = load_cases(evals_root / "cases")
    if version == LEGACY:
        if overlay_path is not None:
            raise ValueError("旧契约不接受新预期覆盖")
        return cases
    overlay = _read(overlay_path or evals_root / "fixtures" / OVERLAY_NAME)
    if (not isinstance(overlay, dict)
            or set(overlay) != {"version", "source_files_sha256", "changes"}
            or overlay["version"] != version):
        raise ValueError("预期覆盖契约结构无效")
    source_files = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted((evals_root / "cases").glob("*.jsonl"))
        if path.stem in {case.category for case in cases}
    }
    if overlay["source_files_sha256"] != source_files:
        raise ValueError("评测源文件发生漂移，必须显式迁移")
    raw_rows: dict[str, dict] = {}
    for name in source_files:
        for line in (evals_root / "cases" / name).read_text(encoding="utf-8").splitlines():
            if line.strip():
                raw = json.loads(line, object_pairs_hook=_unique_object)
                raw_rows[raw["id"]] = raw
    changes = overlay["changes"]
    if not isinstance(changes, list) or not changes:
        raise ValueError("预期覆盖必须为非空列表")
    by_id = {case.id: replace(case, evaluation_contract=version) for case in cases}
    seen: set[str] = set()
    for change in changes:
        if (not isinstance(change, dict) or set(change) - _PATCH_FIELDS
                or not {"id", "source_sha256", "reason", "expected_points", "rubric"} <= set(change)):
            raise ValueError("预期覆盖存在非法或缺失字段")
        cid = change["id"]
        if not isinstance(cid, str) or cid not in by_id or cid in seen:
            raise ValueError("预期覆盖 ID 未知或重复")
        seen.add(cid)
        if change["source_sha256"] != row_sha256(raw_rows[cid]):
            raise ValueError("预期覆盖源行哈希不匹配")
        before = by_id[cid]
        if before.category not in {"refusal", "capability_fallback"}:
            raise ValueError("本契约只迁移拒答与能力预期")
        for key in ("reason", "rubric"):
            if not isinstance(change[key], str) or not change[key].strip():
                raise ValueError("预期覆盖说明必须为非空字符串")
        points = change["expected_points"]
        if not isinstance(points, list) or not points or any(
            not isinstance(point, str) or not point.strip() for point in points
        ):
            raise ValueError("必须要点必须为非空字符串列表")
        policy = change.get("citation_policy", before.citation_policy)
        if policy != before.citation_policy and (
            policy != BOUNDARY_POLICY or not before.expected_citations
            or before.citation_policy != "required"
        ):
            raise ValueError("不允许删除或任意放宽引用条件")
        by_id[cid] = replace(before, expected_points=points, rubric=change["rubric"],
                            citation_policy=policy)
    return [by_id[case.id] for case in cases]


def contract_metadata(version: str, cases: list[QaCase], evals_root: Path) -> dict:
    """报告按同一来源重建有效样本，防止自报版本与实际判分不一致。"""
    authoritative = {case.id: case for case in load_contract_cases(evals_root, version)}
    if len({case.id for case in cases}) != len(cases) or any(
        authoritative.get(case.id) != case for case in cases
    ):
        raise ValueError("报告用例与评测契约不匹配")
    template = template_for(version)
    meta = {
        "version": version,
        "judge_template": {"name": template.name,
                           "sha256": hashlib.sha256(template.read_bytes()).hexdigest()},
        "parser": "structured_atoms_v6" if version == NO_INFORMATION else "single_label",
        "effective_cases_sha256": row_sha256({
            case.id: asdict(case) for case in sorted(cases, key=lambda item: item.id)
        }),
    }
    if version == NO_INFORMATION:
        overlay = evals_root / "fixtures" / OVERLAY_NAME
        meta["expectations_overlay"] = {
            "name": overlay.name, "sha256": hashlib.sha256(overlay.read_bytes()).hexdigest(),
        }
        rubric = evals_root / "rubric_v3.md"
        meta["rubric"] = {"name": rubric.name,
                          "sha256": hashlib.sha256(rubric.read_bytes()).hexdigest()}
        meta["calibration_status"] = "pending"
    return meta
