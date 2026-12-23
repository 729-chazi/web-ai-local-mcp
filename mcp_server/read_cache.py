"""会话级重复读文件去重缓存（mcp_server/read_cache.py，v2.8.0）。

防止网页 AI 在长对话中反复整篇重读同一个未改动的大文件导致上下文迅速膨胀：
- 仅对达到最小体积门槛（默认 2 KB）的常规内容读取生效，不影响小文件与负数尾行读取；
- 校验文件 mtime_ns、size 与 SHA-256 前缀，文件一旦有任何修改（工具写入或外部改动）自动失效；
- 仅当本次请求行区被先前同版本已读范围完整覆盖时返回极简未变化提示，并支持 force=True 随时强制重读。
"""

from __future__ import annotations

from collections import OrderedDict
import os
from pathlib import Path
import threading
from typing import Any, Iterable

from mcp_server.file_utils import _compute_file_sha256_prefix
from orchestrator.guard import base_session_id
from secrets_guard import redact_secrets

_DEFAULT_MIN_DEDUP_BYTES = 2048
_MAX_VERIFY_SHA_BYTES = 512 * 1024
_MAX_SESSIONS = 64
_MAX_FILES_PER_SESSION = 200
_MAX_RANGES_PER_FILE = 24

_LOCK = threading.Lock()
# session_id -> OrderedDict[canon_path, dict[str, Any]]
_CACHE: OrderedDict[str, OrderedDict[str, dict[str, Any]]] = OrderedDict()


def is_read_dedup_enabled() -> bool:
    raw = str(os.environ.get("MCP_READ_DEDUP", "1") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def get_min_dedup_bytes() -> int:
    raw = str(os.environ.get("MCP_READ_DEDUP_MIN_BYTES") or "").strip()
    if raw:
        try:
            return max(256, min(int(raw), 65536))
        except ValueError:
            pass
    return _DEFAULT_MIN_DEDUP_BYTES


def _canon(target: Path) -> str:
    try:
        resolved = target.resolve()
    except OSError:
        resolved = target
    return os.path.normcase(str(resolved))


def _merge_ranges(ranges: list[tuple[int, int, bool]]) -> list[tuple[int, int, bool]]:
    if not ranges:
        return []
    ordered = sorted(ranges, key=lambda r: (r[0], 0 if r[2] else 1, -r[1]))
    merged: list[tuple[int, int, bool]] = []
    for s, e, eof in ordered:
        if not merged:
            merged.append((s, e, eof))
            continue
        ps, pe, peof = merged[-1]
        if peof and ps <= s:
            continue
        if s <= pe + 1:
            merged[-1] = (ps, max(pe, e), peof or eof)
        else:
            merged.append((s, e, eof))
    return merged[-_MAX_RANGES_PER_FILE:]


def check_duplicate_read(
    session_id: str,
    target: Path,
    start_line: int,
    end_line: int | None,
    *,
    force: bool = False,
) -> str | None:
    """若同会话已读过该未改动文件的覆盖行区，返回极简未变化提示；否则返回 None。"""
    if force or not is_read_dedup_enabled() or start_line < 0:
        return None
    try:
        if not target.is_file():
            return None
        st = target.stat()
    except OSError:
        return None
    if st.st_size < get_min_dedup_bytes():
        return None

    sid = base_session_id(session_id or "default")
    ck = _canon(target)
    with _LOCK:
        sess_map = _CACHE.get(sid)
        entry = sess_map.get(ck) if sess_map is not None else None
        if entry is None:
            return None
        cached_mtime = entry.get("mtime_ns")
        cached_size = entry.get("size")
        cached_sha = str(entry.get("sha16") or "")
        ranges = list(entry.get("ranges") or [])

    # 校验文件确实未发生变化（先比对 stat，文件 <= 512 KB 时再核对 sha16 防同时间戳同体积改动）
    if st.st_size != cached_size or st.st_mtime_ns != cached_mtime:
        invalidate_read_cache([target])
        return None
    if cached_sha and st.st_size <= _MAX_VERIFY_SHA_BYTES:
        cur_sha = _compute_file_sha256_prefix(target)
        if not cur_sha or cur_sha != cached_sha:
            invalidate_read_cache([target])
            return None

    req_s = max(1, int(start_line))
    req_e = max(req_s, int(end_line)) if end_line is not None else None
    covered = False
    for prev_s, prev_e, prev_eof in ranges:
        if prev_s <= req_s:
            if req_e is None:
                if prev_eof:
                    covered = True
                    break
            else:
                if prev_eof or prev_e >= req_e:
                    covered = True
                    break
    if not covered:
        return None

    rng_desc = f"L{req_s}-EOF" if req_e is None else f"L{req_s}-L{req_e}"
    sha_tag = f"，sha256:{cached_sha}" if cached_sha else ""
    return redact_secrets(
        f"[未变化 · 已跳过重复读取] {target}（{rng_desc}{sha_tag}）与本会话已读内容完全一致且无改动；"
        "如需重看原文请传 force=True。"
    )


def record_read_cache(
    session_id: str,
    target: Path,
    start_line: int,
    last_shown: int,
    *,
    reached_eof: bool,
    sha16: str = "",
    mtime_ns: int | None = None,
    size: int | None = None,
) -> None:
    """登记本次成功读取的文件指纹与行区（优先使用读取期间 fstat 捕获的 mtime_ns/size 避免 TOCTOU）。"""
    if not is_read_dedup_enabled() or start_line < 1 or last_shown < start_line:
        return
    if mtime_ns is not None and size is not None:
        eff_mtime_ns = int(mtime_ns)
        eff_size = int(size)
    else:
        try:
            if not target.is_file():
                return
            st = target.stat()
        except OSError:
            return
        eff_mtime_ns = st.st_mtime_ns
        eff_size = st.st_size
    if eff_size < get_min_dedup_bytes():
        return

    sid = base_session_id(session_id or "default")
    ck = _canon(target)
    sha_val = str(sha16 or "").strip()
    if not sha_val and mtime_ns is None and eff_size <= _MAX_VERIFY_SHA_BYTES:
        sha_val = _compute_file_sha256_prefix(target)

    with _LOCK:
        sess_map = _CACHE.get(sid)
        if sess_map is None:
            while len(_CACHE) >= _MAX_SESSIONS:
                _CACHE.popitem(last=False)
            sess_map = OrderedDict()
            _CACHE[sid] = sess_map
        else:
            _CACHE.move_to_end(sid)

        entry = sess_map.get(ck)
        if (
            entry is not None
            and entry.get("mtime_ns") == eff_mtime_ns
            and entry.get("size") == eff_size
            and str(entry.get("sha16") or "") == sha_val
        ):
            ranges = list(entry.get("ranges") or [])
            ranges.append((int(start_line), int(last_shown), bool(reached_eof)))
            entry["ranges"] = _merge_ranges(ranges)
            sess_map.move_to_end(ck)
        else:
            while len(sess_map) >= _MAX_FILES_PER_SESSION:
                sess_map.popitem(last=False)
            sess_map[ck] = {
                "mtime_ns": eff_mtime_ns,
                "size": eff_size,
                "sha16": sha_val,
                "ranges": [(int(start_line), int(last_shown), bool(reached_eof))],
            }


def invalidate_read_cache(targets: Iterable[Path | str]) -> None:
    """文件被写入、修改或回滚后，立刻清除所有会话中该文件的去重缓存。"""
    canon_keys = {_canon(Path(t)) for t in targets if t}
    if not canon_keys:
        return
    with _LOCK:
        for sess_map in _CACHE.values():
            for ck in canon_keys:
                sess_map.pop(ck, None)


def reset_read_cache(session_id: str = "") -> None:
    """清空指定会话或全部会话的重复读缓存（换新窗或测试清理调用）。"""
    with _LOCK:
        if not session_id:
            _CACHE.clear()
        else:
            _CACHE.pop(base_session_id(session_id), None)
