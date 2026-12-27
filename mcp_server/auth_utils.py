"""Shared constant-time token comparison and single-line log sanitization helpers.

Centralizes security-critical primitives so endpoints and bus helpers never drift
on timing-safe comparisons or log-line injection / ANSI escape stripping.
"""

from __future__ import annotations

import hmac
import re
from typing import Any

from secrets_guard import redact_secrets

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CONTROL_WS_RE = re.compile(r"[\r\n\t\x00-\x1f\x7f\u0085\u2028\u2029]+")


def constant_time_equal(expected: Any, provided: Any) -> bool:
    """Compare two secrets in constant time; returns False on non-str or empty inputs."""
    if not isinstance(expected, str) or not isinstance(provided, str):
        return False
    if not expected or not provided:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), provided.encode("utf-8"))


def sanitize_log_line(value: Any, *, max_len: int = 120, default: str = "") -> str:
    """Redact secrets, strip ANSI/control chars, collapse newlines, and bound length."""
    raw = str(value if value is not None else "")
    if not raw:
        return default
    no_ansi = _ANSI_ESCAPE_RE.sub("", raw)
    redacted = redact_secrets(no_ansi)
    single_line = _CONTROL_WS_RE.sub(" ", redacted).strip()
    if max_len > 0:
        single_line = single_line[:max_len].strip()
    return single_line or default
