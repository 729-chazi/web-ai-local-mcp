"""Lightweight, bounded, zero-PII per-tool latency and error-rate metrics.

Tracks call counts, `isError` / non-ok failure rates, and p50/p95/max latencies
using fixed-size ring buffers so memory usage is strictly O(1) over long uptimes.

- `get_health_summary()` returns coarse aggregates ONLY (no tool names, paths,
  or error text) and is safe for unauthenticated `/health` probes.
- `get_detailed_metrics()` returns per-tool breakdowns intended exclusively for
  loopback-authenticated `/activity/metrics`.
"""

from __future__ import annotations

import math
import re
import threading
from collections import deque
from typing import Any

_MAX_SAMPLES_PER_TOOL = 256
_MAX_GLOBAL_SAMPLES = 512
_MAX_DISTINCT_TOOLS = 128
_SAFE_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")

_LOCK = threading.Lock()
_TOTAL_CALLS = 0
_TOTAL_ERRORS = 0
_GLOBAL_LATENCIES: deque[float] = deque(maxlen=_MAX_GLOBAL_SAMPLES)
_BY_TOOL: dict[str, dict[str, Any]] = {}


def _percentile(samples: list[float], pct: float) -> float | None:
    if not samples:
        return None
    ordered = sorted(samples)
    if len(ordered) == 1:
        return round(ordered[0], 1)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 1)


def record_tool_call(
    tool_name: str,
    *,
    duration_ms: float | int | None = None,
    is_error: bool = False,
) -> None:
    """Record a single tool/action observation safely without raising."""
    global _TOTAL_CALLS, _TOTAL_ERRORS
    name = str(tool_name or "").strip()
    if not name or not _SAFE_TOOL_NAME_RE.fullmatch(name):
        name = "other"

    clean_ms: float | None = None
    if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool):
        val = float(duration_ms)
        if math.isfinite(val) and val >= 0.0:
            clean_ms = val

    with _LOCK:
        _TOTAL_CALLS += 1
        if is_error:
            _TOTAL_ERRORS += 1
        if clean_ms is not None:
            _GLOBAL_LATENCIES.append(clean_ms)

        bucket = _BY_TOOL.get(name)
        if bucket is None:
            if len(_BY_TOOL) >= _MAX_DISTINCT_TOOLS:
                name = "other"
                bucket = _BY_TOOL.get(name)
            if bucket is None:
                bucket = {
                    "count": 0,
                    "errors": 0,
                    "max_ms": 0.0,
                    "samples": deque(maxlen=_MAX_SAMPLES_PER_TOOL),
                }
                _BY_TOOL[name] = bucket

        bucket["count"] += 1
        if is_error:
            bucket["errors"] += 1
        if clean_ms is not None:
            bucket["samples"].append(clean_ms)
            if clean_ms > bucket["max_ms"]:
                bucket["max_ms"] = clean_ms


def get_health_summary() -> dict[str, Any]:
    """Return coarse, zero-PII aggregate metrics safe for unauthenticated /health."""
    with _LOCK:
        total = _TOTAL_CALLS
        errors = _TOTAL_ERRORS
        samples = list(_GLOBAL_LATENCIES)
    return {
        "total_calls": total,
        "error_count": errors,
        "error_rate": round(errors / total, 4) if total > 0 else 0.0,
        "p95_ms": _percentile(samples, 95.0),
    }


def get_detailed_metrics() -> dict[str, Any]:
    """Return per-tool latency and error-rate breakdown for loopback admin /activity/metrics."""
    with _LOCK:
        total = _TOTAL_CALLS
        errors = _TOTAL_ERRORS
        global_samples = list(_GLOBAL_LATENCIES)
        snapshot = {
            k: (v["count"], v["errors"], v["max_ms"], list(v["samples"]))
            for k, v in _BY_TOOL.items()
        }

    by_tool: dict[str, dict[str, Any]] = {}
    for name, (count, err_cnt, max_ms, samples) in sorted(
        snapshot.items(), key=lambda kv: (-kv[1][0], kv[0])
    ):
        by_tool[name] = {
            "count": count,
            "errors": err_cnt,
            "error_rate": round(err_cnt / count, 4) if count > 0 else 0.0,
            "timed_count": len(samples),
            "p50_ms": _percentile(samples, 50.0),
            "p95_ms": _percentile(samples, 95.0),
            "max_ms": round(max_ms, 1) if samples else None,
        }

    return {
        "summary": {
            "total_calls": total,
            "error_count": errors,
            "error_rate": round(errors / total, 4) if total > 0 else 0.0,
            "p50_ms": _percentile(global_samples, 50.0),
            "p95_ms": _percentile(global_samples, 95.0),
        },
        "by_tool": by_tool,
    }


def reset_metrics() -> None:
    """Reset in-memory counters (intended for unit tests)."""
    global _TOTAL_CALLS, _TOTAL_ERRORS
    with _LOCK:
        _TOTAL_CALLS = 0
        _TOTAL_ERRORS = 0
        _GLOBAL_LATENCIES.clear()
        _BY_TOOL.clear()
