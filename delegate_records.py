"""Private, bounded local delegation results and lifecycle receipts.

The limit is a resource boundary, not a license to silently omit findings.
Only validated structured reports are stored; lifecycle files contain metadata
only. Neither store is exposed through the unauthenticated activity feed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any

RECORD_HOME = Path.home() / ".gemini-local-mcp"
MAX_REPORT_BYTES = 256 * 1024
MAX_RECORD_BYTES = MAX_REPORT_BYTES + 16 * 1024
MAX_LIFECYCLE_BYTES = 4096
MAX_FORMAT_EVIDENCE_BYTES = MAX_REPORT_BYTES
MAX_FORMAT_EVIDENCE_RECORD_BYTES = 2 * 1024 * 1024
_FORMAT_EVIDENCE_ID = re.compile(r"format-evidence-[0-9a-f]{32}\Z")
REPORT_FIELDS = ("blockers", "mediums", "minors", "next_actions", "artifacts", "unchecked")
_REPORT_ID = re.compile(r"report-[0-9a-f]{32}\Z")
_RUN_ID = re.compile(r"[0-9a-f]{32}\Z")
_LIFECYCLE_CACHE_LOCK = threading.Lock()
_LIFECYCLE_CACHE: tuple[tuple[Any, ...], list[dict[str, Any]]] | None = None
STATES = frozenset({"running", "passed", "failed", "incomplete", "needs_human", "cancelled", "error"})


def json_bytes(obj: dict[str, Any]) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _count_items(report: dict[str, Any]) -> dict[str, int]:
    return {k: len(report.get(k) or []) for k in REPORT_FIELDS}


def bound_report(report: dict[str, Any], max_bytes: int = MAX_REPORT_BYTES) -> dict[str, Any]:
    """Keep all findings within the resource limit, else expose explicit partial status/counts.

    Oversize reports are not retried as short 'passed' verdicts. Preserve whole
    findings in severity order; very large single findings are explicitly omitted.
    """
    if len(json_bytes(report)) <= max_bytes:
        return report
    counts = report.get("report_original_counts") or _count_items(report)
    partial = {k: v for k, v in report.items() if k not in REPORT_FIELDS and k != "summary"}
    partial.update({
        "status": "needs_human" if report.get("status") == "needs_human" else "failed",
        "summary": "Report exceeds the local resource limit; retained evidence is incomplete.",
        "review_complete": False, "report_complete": False,
        "report_limit_hit": "size", "report_original_counts": counts,
        "report_summary_omitted": True,
    })
    partial.update({k: [] for k in REPORT_FIELDS if k in report})
    # Reserve space for exact omitted counts before fitting complete items.
    partial["report_omitted_counts"] = dict(counts)
    # The size accounting includes json structure, UTF-8, and the counts themselves.
    if len(json_bytes(partial)) > max_bytes:
        # Explicit zero counts are optional when a caller supplies a tiny
        # testing/preview budget. The actual report limit is far larger.
        counts = {key: count for key, count in counts.items() if count}
        partial["report_original_counts"] = counts
        partial["report_omitted_counts"] = dict(counts)
        partial["summary"] = "Report incomplete: size limit."
        if len(json_bytes(partial)) > max_bytes:
            raise ValueError("report limit too small for explicit incomplete metadata")
    # Keep the original summary when it fits without sacrificing the structured findings.
    original_summary = report.get("summary")
    if isinstance(original_summary, str) and len(original_summary.encode("utf-8")) <= 1024:
        proposal = {**partial, "summary": original_summary, "report_summary_omitted": bool(report.get("report_summary_omitted"))}
        if len(json_bytes(proposal)) <= max_bytes:
            partial = proposal
    for key in ("blockers", "unchecked", "mediums", "minors", "next_actions", "artifacts"):
        if key not in report:
            continue
        current = partial[key]
        used = len(json_bytes(partial))
        for item in report[key]:
            extra = len(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            if current:
                extra += 1
            if used + extra > max_bytes:
                # A large item cannot prevent smaller, independent later findings.
                continue
            current.append(item)
            used += extra
        if key in counts:
            partial["report_omitted_counts"][key] = counts[key] - len(current)
    assert len(json_bytes(partial)) <= max_bytes
    return partial


def _private_dir(name: str, *, create: bool) -> Path:
    base = RECORD_HOME
    path = base / name
    for directory in (base, path):
        if create:
            directory.mkdir(mode=0o700, exist_ok=True)
        st = directory.lstat()
        if not stat.S_ISDIR(st.st_mode):
            raise OSError("private record directory is not a directory")
        if os.name == "posix":
            if st.st_uid != os.getuid():
                raise OSError("private record directory owner is unsafe")
            if st.st_mode & 0o077:
                if not create:
                    raise OSError("private record directory permissions are unsafe")
                # Upgrade our existing same-owner state directory, but never
                # follow a symlink or chmod a directory substituted after lstat.
                fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                             | getattr(os, "O_NOFOLLOW", 0))
                try:
                    verified = os.fstat(fd)
                    if not stat.S_ISDIR(verified.st_mode) or verified.st_uid != os.getuid() or (verified.st_dev, verified.st_ino) != (st.st_dev, st.st_ino):
                        raise OSError("private record directory changed")
                    os.fchmod(fd, 0o700)
                finally:
                    os.close(fd)
    return path


def _write_record(directory: str, name: str, data: dict[str, Any], limit: int) -> None:
    raw = json_bytes(data)
    if len(raw) > limit:
        raise ValueError("private record exceeds safe size")
    path = _private_dir(directory, create=True)
    fd, temp = tempfile.mkstemp(prefix=".record-", suffix=".tmp", dir=path)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path / name)
    finally:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass


def _read_record(directory: str, name: str, limit: int) -> dict[str, Any]:
    path = _private_dir(directory, create=False) / name
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as f:
        meta = os.fstat(f.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_size > limit:
            raise ValueError("invalid private record file")
        if os.name == "posix" and (meta.st_uid != os.getuid() or meta.st_mode & 0o077):
            raise OSError("unsafe private record file permissions")
        raw = f.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("private record exceeds safe size")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("invalid private record")
    return parsed


def write_json_record(directory: str, name: str, data: dict[str, Any], limit: int) -> None:
    """Public contract for atomic 0o700/0o600 JSON record writes with fsync + os.replace."""
    _write_record(directory, name, data, limit)


def read_json_record(directory: str, name: str, limit: int) -> dict[str, Any]:
    """Public contract for O_NOFOLLOW + owner/mode-checked JSON dict record reads."""
    return _read_record(directory, name, limit)


def persist_format_evidence(text: str) -> dict[str, Any]:
    """Retain a redacted original response locally, not in the activity feed.

    Never truncate it to fit. A failed save is an explicit incomplete result.
    """
    if not isinstance(text, str):
        return {"saved": False, "reason": "invalid_text"}
    try:
        raw = text.encode("utf-8")
    except UnicodeError:
        return {"saved": False, "reason": "invalid_text"}
    meta = {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    if len(raw) > MAX_FORMAT_EVIDENCE_BYTES:
        return {**meta, "saved": False, "reason": "size_limit"}
    eid = "format-evidence-" + uuid.uuid4().hex
    record = {**meta, "evidence_id": eid, "text": text}
    try:
        _write_record("delegate-format-evidence", eid+".json", record, MAX_FORMAT_EVIDENCE_RECORD_BYTES)
    except (OSError, ValueError):
        return {**meta, "saved": False, "reason": "unavailable"}
    return {**meta, "saved": True, "evidence_id": eid}


def read_format_evidence(evidence_id: str) -> dict[str, Any]:
    if not _FORMAT_EVIDENCE_ID.fullmatch(evidence_id):
        raise ValueError("invalid format evidence id")
    record = _read_record("delegate-format-evidence", evidence_id+".json", MAX_FORMAT_EVIDENCE_RECORD_BYTES)
    text = record.get("text")
    if not isinstance(text, str) or record.get("evidence_id") != evidence_id:
        raise ValueError("invalid format evidence record")
    raw = text.encode("utf-8")
    if len(raw) > MAX_FORMAT_EVIDENCE_BYTES or record.get("bytes") != len(raw) or record.get("sha256") != hashlib.sha256(raw).hexdigest():
        raise ValueError("invalid format evidence integrity")
    return record


def persist_report(report: dict[str, Any]) -> dict[str, Any]:
    """Store a sanitized report atomically; failure must not produce a green verdict."""
    out = dict(report)
    rid = "report-" + uuid.uuid4().hex
    out.setdefault("report_complete", True)
    out["report_counts"] = _count_items(out)
    out["report_id"] = rid
    out["report_saved"] = True
    try:
        _write_record("delegate-reports", rid + ".json", out, MAX_RECORD_BYTES)
    except (OSError, ValueError):
        out.pop("report_id", None)
        out["report_saved"] = False
        out["review_complete"] = False
        if out.get("status") == "passed":
            out["status"] = "failed"
        out["report_storage_error"] = "unavailable"
    return out


def read_report(report_id: str) -> dict[str, Any]:
    if not _REPORT_ID.fullmatch(report_id):
        raise ValueError("invalid report id")
    result = _read_record("delegate-reports", report_id + ".json", MAX_RECORD_BYTES)
    if result.get("report_id") != report_id or result.get("report_saved") is not True:
        raise ValueError("invalid saved report")
    return result


def valid_group(group: str) -> bool:
    # Same opaque project key syntax used by the monitor, no canonical paths.
    return bool(re.fullmatch(r"project:[0-9a-f]{64}:[^\x00-\x1f\x7f/\\]{1,100}", group)) or group in (
        "工作区通用", "未归属 · 独立审查", "未归属 · AI Studio", "未归属 · 网页委派"
    )


def write_lifecycle(record: dict[str, Any]) -> None:
    rid = str(record.get("run_id") or "")
    if not _RUN_ID.fullmatch(rid) or record.get("state") not in STATES or not valid_group(str(record.get("group_key") or "")):
        raise ValueError("invalid delegate lifecycle record")
    _write_record("delegate-lifecycle", rid + ".json", record, MAX_LIFECYCLE_BYTES)


def read_lifecycle(run_id: str) -> dict[str, Any]:
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError("invalid run id")
    record = _read_record("delegate-lifecycle", run_id + ".json", MAX_LIFECYCLE_BYTES)
    if record.get("run_id") != run_id or record.get("state") not in STATES or not valid_group(str(record.get("group_key") or "")):
        raise ValueError("invalid delegate lifecycle record")
    return record


def recent_lifecycles(limit: int = 60) -> list[dict[str, Any]]:
    """Read bounded metadata; cache idle polls by atomic-rename directory stamp."""
    global _LIFECYCLE_CACHE
    limit = max(0, min(limit, 100))
    try:
        directory = _private_dir("delegate-lifecycle", create=False)
        st = directory.stat()
        cache_key = (str(directory), st.st_dev, st.st_ino, st.st_mtime_ns, limit)
        with _LIFECYCLE_CACHE_LOCK:
            if _LIFECYCLE_CACHE and _LIFECYCLE_CACHE[0] == cache_key:
                return [dict(x) for x in _LIFECYCLE_CACHE[1]]
        candidates = []
        for p in directory.iterdir():
            try:
                if _RUN_ID.fullmatch(p.stem) and p.suffix == ".json" and not p.is_symlink():
                    candidates.append((p.stat().st_mtime_ns, p.stem))
            except OSError:
                continue
    except OSError:
        return []
    out = []
    for _, rid in sorted(candidates, reverse=True)[:limit]:
        try:
            out.append(read_lifecycle(rid))
        except (OSError, ValueError):
            continue
    try:
        if directory.stat().st_mtime_ns == st.st_mtime_ns:
            with _LIFECYCLE_CACHE_LOCK:
                _LIFECYCLE_CACHE = (cache_key, out)
    except OSError:
        pass
    return [dict(x) for x in out]
