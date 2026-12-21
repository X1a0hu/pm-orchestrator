"""Per-request accounting. Only transport counters and host labels enter the ledger."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Literal

from pydantic import Field

from pm_orchestrator import models as m
from pm_orchestrator.cross_review import _safe_model
from pm_orchestrator.memory import redact


def label(value: object, secret: str = "") -> str:
    name = _safe_model(value)
    return name if name == redact(name) and not (secret and secret in name) else ""


def _get(data, key):
    return data.get(key) if isinstance(data, dict) else getattr(data, key, None)


def _number(data, *keys: str) -> int | None:
    for path in keys:
        value = data
        for key in path.split("."):
            value = _get(value, key)
        # Counts arrive as non-negative integers. Ignore malformed data, including bool.
        if type(value) is int and 0 <= value <= 10**12:
            return value
    return None


def counters(data) -> dict[str, int]:
    """Recognize usage metadata from Chat Completions, Codex and ACP envelopes."""
    inputs = _number(data, "prompt_tokens", "input_tokens", "inputTokens", "promptTokenCount", "prompt_token_count")
    outputs = _number(data, "completion_tokens", "output_tokens", "outputTokens", "candidatesTokenCount",
                      "candidates_token_count")
    cached = _number(data, "prompt_tokens_details.cached_tokens", "input_tokens_details.cached_tokens",
                     "prompt_cache_hit_tokens", "cached_input_tokens", "cachedInputTokens", "cachedReadTokens",
                     "cachedContentTokenCount", "cached_content_token_count")
    reasoning = _number(data, "completion_tokens_details.reasoning_tokens", "output_tokens_details.reasoning_tokens",
                        "reasoning_tokens", "reasoning_output_tokens", "reasoningOutputTokens", "thoughtTokens",
                        "thoughtsTokenCount", "thoughts_token_count")
    total = _number(data, "total_tokens", "totalTokens", "totalTokenCount", "total_token_count")
    if total is None and inputs is not None and outputs is not None:
        total = inputs + outputs
    if inputs is not None and cached is not None and cached > inputs:
        cached = None
    values = {"input_tokens": inputs, "output_tokens": outputs, "total_tokens": total,
              "cached_input_tokens": cached, "reasoning_tokens": reasoning}
    return {k: v for k, v in values.items() if v is not None}


class UsageRecord(m.StrictModel):
    actor: str
    phase: str
    backend: m.HarnessBackend
    model: str
    model_source: Literal["runtime", "requested", "unknown"]
    effort: m.ReasoningEffort | None
    spec_version: int | None
    order_id: str
    attempt_id: str
    created_at: str = Field(default_factory=m.utc_now_iso)
    duration_ms: int
    prompt_chars: int
    session_reused: bool | None
    failed: bool
    source: Literal["runtime", "unavailable"]
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_input_tokens: int | None = None
    reasoning_tokens: int | None = None


@dataclass(frozen=True)
class Scope:
    sink: Callable[[str, UsageRecord], None] | None
    project_id: str
    actor: str
    phase: str
    backend: m.HarnessBackend
    spec_version: int | None = None
    order_id: str = ""
    attempt_id: str = ""


# One custom API client can be used concurrently by several members. Bind the scope
# to the current call instead of changing attributes on the shared SDK client.
_api_scope: ContextVar[Scope | None] = ContextVar("api_usage_scope", default=None)


@contextmanager
def api_scope(scope: Scope):
    token = _api_scope.set(scope)
    try:
        yield
    finally:
        _api_scope.reset(token)


@dataclass
class Call:
    submitted: bool = False
    session_reused: bool | None = None
    runtime_model: str = ""
    counts: dict[str, int] = field(default_factory=dict)


def _text_size(messages: list[dict]) -> int:
    # Image bytes, hidden SDK fields and tool schemas are excluded.
    size = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            size += len(content)
        elif isinstance(content, list):
            size += sum(len(p["text"]) for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))
    return size


@contextmanager
def measure(messages, model, effort, *, scope: Scope | None = None) -> Iterator[Call]:
    scope = scope or _api_scope.get()
    call = Call()
    start = time.monotonic()
    failed = True
    try:
        yield call
        failed = False
    finally:
        if call.submitted and scope and scope.sink:
            # A lost accounting write must never turn a submitted operation into a retry.
            try:
                actual, requested = label(call.runtime_model), label(model)
                scope.sink(scope.project_id, UsageRecord(
                    actor=label(scope.actor), phase=scope.phase, backend=scope.backend, model=actual or requested,
                    model_source="runtime" if actual else "requested" if requested else "unknown", effort=effort,
                    spec_version=scope.spec_version, order_id=label(scope.order_id), attempt_id=label(scope.attempt_id),
                    duration_ms=max(0, round((time.monotonic() - start) * 1000)), prompt_chars=_text_size(messages),
                    session_reused=call.session_reused, failed=failed, **call.counts,
                    source="runtime" if call.counts else "unavailable"))
            except Exception:  # noqa: BLE001 - external observers must not invalidate a submitted request
                logging.getLogger(__name__).warning("本次模型用量记录未保存")


GroupBy = Literal["actor", "model", "phase", "attempt"]
# Typed columns keep a long session's on-demand aggregate inexpensive. Only host
# fields are stored, regardless of extra attributes on a provider response.
_COLUMNS = ("project_id", *UsageRecord.model_fields)
INSERT = f"INSERT INTO usage_ledger({','.join(_COLUMNS)}) VALUES({','.join(':' + f for f in _COLUMNS)})"
_GROUPS = {
    "actor": ("actor",),
    "model": ("backend", "model", "model_source", "effort"),
    "phase": ("phase",),
    "attempt": ("order_id", "attempt_id", "spec_version"),
}
_TOTALS = """
    COUNT(*) AS calls,
    COUNT(total_tokens) AS reported_calls,
    COUNT(input_tokens) AS input_calls,
    COUNT(output_tokens) AS output_calls,
    COUNT(cached_input_tokens) AS cache_calls,
    COUNT(session_reused) AS session_calls,
    SUM(session_reused) AS reused_calls,
    SUM(failed) AS failed_calls,
    SUM(input_tokens) AS input_tokens,
    SUM(output_tokens) AS output_tokens,
    SUM(total_tokens) AS total_tokens,
    SUM(reasoning_tokens) AS reasoning_tokens,
    SUM(cached_input_tokens) AS cached_input_tokens,
    SUM(input_tokens) FILTER (WHERE cached_input_tokens IS NOT NULL) AS cache_sample_input,
    SUM(cached_input_tokens) FILTER (WHERE input_tokens IS NOT NULL) AS cache_sample_hits,
    SUM(duration_ms) AS duration_ms,
    SUM(prompt_chars) AS prompt_chars
"""


def summarize(db: sqlite3.Connection, project_id: str, group_by: GroupBy, offset: int, limit: int) -> dict:
    # The only interpolated SQL identifiers come from _GROUPS. Keep the read in
    # one database snapshot, with no ledger scan on project detail or SSE paths.
    fields = ",".join(_GROUPS[group_by])
    totals = db.execute(f"SELECT {_TOTALS} FROM usage_ledger WHERE project_id=?", (project_id,)).fetchone()
    groups = db.execute(f"""SELECT {fields},{_TOTALS} FROM usage_ledger WHERE project_id=?
                            GROUP BY {fields} ORDER BY MAX(rowid) DESC LIMIT ? OFFSET ?""",
                        (project_id, limit + 1, offset)).fetchall()
    return {"totals": dict(totals), "group_by": group_by, "groups": [dict(r) for r in groups[:limit]],
            "has_more": len(groups) > limit}
