"""文件原子写入、SHA-256 乐观锁校验、符号链接检查与体积格式化工具。"""

from __future__ import annotations

import hashlib
import hmac
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
from typing import Any

_MAX_SHA256_READ_BYTES = 32 * 1024 * 1024
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{16,64}$")


def _is_binary_bytes(sample: bytes) -> bool:
    if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
        return False
    return b"\x00" in sample


def _human_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _atomic_write_text(target: Path, content: str, *, exclusive: bool = False) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if exclusive:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        return
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tf.write(content)
            tf.flush()
            try:
                os.fsync(tf.fileno())
            except OSError:
                pass
            tmp_path = tf.name
        if target.exists() and sys.platform != "win32":
            try:
                os.chmod(tmp_path, target.stat().st_mode & 0o777)
            except OSError:
                pass
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    """Atomically write exact raw bytes to target without newline or encoding normalization."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.tmp.{secrets.token_hex(4)}"
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if target.exists() and sys.platform != "win32":
            try:
                os.chmod(tmp_path, target.stat().st_mode & 0o777)
            except OSError:
                pass
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _find_symlink_in_path(path: Path) -> Path | None:
    """检查目标路径及全部祖先目录是否存在符号链接（忽略 macOS 系统顶层别名 /tmp、/var、/etc）。"""
    if path.is_symlink():
        return path
    for parent in path.parents:
        if parent == Path("/"):
            break
        if parent.is_symlink():
            if sys.platform == "darwin" and parent in (Path("/tmp"), Path("/var"), Path("/etc")):
                continue
            return parent
    return None


def _compute_file_sha256_prefix(target: Path, max_bytes: int = _MAX_SHA256_READ_BYTES) -> str | None:
    """Stream-hash raw file bytes and return the first 16 hex chars, or None if oversized/unreadable."""
    try:
        if target.stat().st_size > max_bytes:
            return None
        h = hashlib.sha256()
        total_read = 0
        with target.open("rb") as fb:
            while True:
                chunk = fb.read(65536)
                if not chunk:
                    break
                total_read += len(chunk)
                if total_read > max_bytes:
                    return None
                h.update(chunk)
        return h.hexdigest()[:16]
    except OSError:
        return None


def _normalize_expected_sha256(raw: Any, item_prefix: str = "") -> tuple[str | None, str]:
    """Validate optional expected_sha256 (accepts `sha256:<hex>` or bare 16..64 hex chars)."""
    if raw is None or raw == "":
        return None, ""
    if not isinstance(raw, str):
        return None, f"错误：{item_prefix}expected_sha256 必须是字符串（如 sha256:<16hex>）。"
    cleaned = raw.strip().lower()
    if not cleaned:
        return None, ""
    if cleaned.startswith("sha256:"):
        cleaned = cleaned[len("sha256:") :].strip()
    if not _SHA256_HEX_RE.match(cleaned):
        return (
            None,
            f"错误：{item_prefix}expected_sha256 格式无效（需 16-64 位十六进制，可选 sha256: 前缀）：{raw}",
        )
    return cleaned, ""


def _verify_expected_sha256(
    raw_bytes: bytes,
    expected_hex: str | None,
    target: Path,
    item_prefix: str = "",
) -> str:
    """Compare raw_bytes SHA-256 against expected_hex using constant-time prefix match."""
    if not expected_hex:
        return ""
    actual_full = hashlib.sha256(raw_bytes).hexdigest()
    cmp_len = len(expected_hex)
    if not hmac.compare_digest(actual_full[:cmp_len], expected_hex):
        return (
            f"错误：{item_prefix}文件 {target} 已被外部修改（乐观锁 CAS 校验失败："
            f"期望 sha256:{expected_hex}，当前 sha256:{actual_full[:cmp_len]}）。"
            "请先重新 read_file 后再编辑。"
        )
    return ""
