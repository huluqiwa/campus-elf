"""Versioned request semantics and server-owned result matching; no topic rules."""

import math
import re
from dataclasses import dataclass, replace
from typing import Any

from app.harness.contracts import Intent, TenantContext
from app.harness.registry import ToolRegistry

RESULTS = frozenset({"document_content", "authorized_evidence", "page_entry",
    "live_business_record", "state_change", "other_clear_result", "capability_catalog", "unspecified"})
FULFILL_RESULTS = RESULTS - {"capability_catalog", "unspecified"}
ENTRY_FIELDS = frozenset({"source_id", "query", "role", "request_mode", "desired_result", "confidence"})
_SOURCE = re.compile(r"[^;；\r\n]*(?:[;；]|\r\n|\r|\n|$)")


@dataclass(frozen=True)
class SourcePart:
    id: str
    text: str
    start: int


@dataclass(frozen=True)
class ResultCapability:
    name: str
    description: str
    results: tuple[str, ...]


ResultSnapshot = tuple[ResultCapability, ...]


@dataclass(frozen=True)
class SemanticEntry:
    source_id: str
    query: str
    role: str
    request_mode: str | None
    desired_result: str | None
    confidence: float | None
    ordinal: int
    invalidated: bool = False


class SemanticError(ValueError):
    """Fixed internal rejection code only."""


def split_sources(message: str) -> tuple[SourcePart, ...]:
    return tuple(SourcePart(f"s{index + 1}", match.group(), match.start())
                 for index, match in enumerate(m for m in _SOURCE.finditer(message) if m.group()))


def result_snapshot(registry: ToolRegistry, ctx: TenantContext) -> ResultSnapshot:
    return tuple(ResultCapability(spec.name, spec.public_description, spec.supported_results)
        for spec in registry.available(ctx) if spec.public_description and spec.supported_results)


def validate_semantic_values(role: object, mode: object, result: object, score: object) -> None:
    if role not in ("request", "constraint", "context"):
        raise SemanticError("semantic_combination")
    if role != "request":
        if mode is not None or result is not None or score is not None:
            raise SemanticError("semantic_combination")
    else:
        if not isinstance(mode, str) or not isinstance(result, str) or not (
            (mode == "fulfill" and result in FULFILL_RESULTS)
            or (mode == "ask_capability" and result in FULFILL_RESULTS | {"capability_catalog"})
            or (mode == "unclear" and result == "unspecified")
        ):
            raise SemanticError("semantic_combination")
        if (isinstance(score, bool) or not isinstance(score, (float, int))
                or not 0 <= score <= 1 or not math.isfinite(score)):
            raise SemanticError("semantic_confidence")


def parse_entries(raw: list[Any], message: str, *, safe_fragments: tuple[str, ...] | None = None) -> tuple[SemanticEntry, ...]:
    """Validate each original source and require structural coverage, never infer omitted semantics."""
    sources = {part.id: part for part in split_sources(message)}
    # Repeated safe text can refer to several positions: require all overlapping
    # original sources, never invent which identical occurrence the model meant.
    allowed_spans: list[tuple[int, int]] = []
    if safe_fragments is not None:
        for fragment in safe_fragments:
            start = message.find(fragment)
            while start >= 0:
                allowed_spans.append((start, start + len(fragment)))
                start = message.find(fragment, start + 1)
    required = {part.id for part in sources.values()
        if part.text.strip(";；\r\n \t") and (safe_fragments is None or any(
            left < part.start + len(part.text) and right > part.start for left, right in allowed_spans))}
    entries = []
    seen: set[tuple[object, ...]] = set()
    for ordinal, value in enumerate(raw):
        if not isinstance(value, dict) or set(value) != ENTRY_FIELDS:
            raise SemanticError("semantic_fields")
        source_id, query, role = value["source_id"], value["query"], value["role"]
        if not isinstance(source_id, str) or source_id not in required:
            raise SemanticError("semantic_source")
        source = sources[source_id]
        if not isinstance(query, str) or not query.strip() or query not in source.text:
            raise SemanticError("semantic_provenance")
        if safe_fragments is not None:
            offsets = [i for i in range(len(source.text)) if source.text.startswith(query, i)]
            if not any(left <= source.start + i and source.start + i + len(query) <= right
                       for i in offsets for left, right in allowed_spans):
                raise SemanticError("semantic_provenance")
        mode, result, score = value["request_mode"], value["desired_result"], value["confidence"]
        validate_semantic_values(role, mode, result, score)
        signature = (source_id, query, role, mode, result)
        if signature in seen:
            raise SemanticError("semantic_duplicate")
        seen.add(signature)
        entries.append(SemanticEntry(source_id, query, role, mode, result,
            float(score) if score is not None else None, ordinal))
    if {entry.source_id for entry in entries} != required:
        raise SemanticError("semantic_coverage")
    return tuple(entries)


def match_entries(entries: tuple[SemanticEntry, ...], capabilities: ResultSnapshot) -> list[Intent]:
    """The model chooses desired results; only this function assigns tool references."""
    intents = []
    for entry in entries:
        if entry.role != "request":
            continue
        kind, ref, name = "platform_capability", None, "kb_qa"
        mode, result = entry.request_mode, entry.desired_result
        matches = [cap for cap in capabilities if result in cap.results]
        matched = matches[0] if len(matches) == 1 else None
        if entry.invalidated or mode == "unclear":
            kind = "uncertain"
        elif mode == "ask_capability":
            if result == "capability_catalog":
                ref = "catalog"
            elif result != "other_clear_result" and matched is not None:
                ref = matched.name
        elif result in {"document_content", "authorized_evidence"}:
            # Both are knowledge requests; unavailable evidence is resolved by
            # the existing authorized retrieval/white-list chain, not by a topic table.
            kind = "knowledge" if matched is not None else "platform_capability"
        elif result in {"page_entry", "live_business_record", "state_change"}:
            kind = "operation"
            # MVP only registers read-only tools. Execution routing must remain
            # restricted to an actually declared page-entry executor.
            if result == "page_entry" and matched is not None and matched.name == "campus.navigate":
                ref, name = matched.name, "navigate"
        intents.append(Intent(name=name, confidence=entry.confidence if entry.confidence is not None else 0.5,
            args={"query": entry.query, "request_kind": kind, "capability_ref": ref}))
    return intents


def invalidate_entries(entries: tuple[SemanticEntry, ...], changed_queries: set[str]) -> tuple[SemanticEntry, ...]:
    return tuple(replace(entry, invalidated=True) if entry.query in changed_queries else entry for entry in entries)


def execution_query(query: str, context: tuple[str, ...]) -> str:
    """Server composition from validated turn text, never the unfiltered original message."""
    return "；".join(dict.fromkeys([*(text for text in context if text not in query), query]))
