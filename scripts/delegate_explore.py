"""Read-only repo tools the AI Studio reviewer can call between turns (v2.4).

The reviewer answers either with its final JSON report or with a request block::

    {"requests": [{"tool": "read", "path": "src/a.py", "start": 120, "end": 220},
                  {"tool": "grep", "pattern": "handleAddPlan", "path": "src"},
                  {"tool": "ls", "path": "src/ui"},
                  {"tool": "git_log", "path": "src/a.py"},
                  {"tool": "git_show", "rev": "HEAD~1", "path": "src/a.py"},
                  {"tool": "git_blame", "path": "src/a.py", "start": 10, "end": 40}]}

Every tool is read-only, confined to the working directory, refuses sensitive files and
caps its output, so a confused or hostile answer cannot write, escape the repo or leak secrets.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any, Callable

MAX_REQUESTS_PER_ROUND = 8
MAX_READ_LINES = 400
MAX_ITEM_BYTES = 40 * 1024
MAX_ROUND_BYTES = 160 * 1024
MAX_GREP_LINES = 120
MAX_LS_ENTRIES = 200
_REV_RE = re.compile(r"^[A-Za-z0-9_.~^/@{}-]{1,80}$")

EXPLORE_PROTOCOL = """\
## Investigating before you answer (read-only repo tools)
You may inspect the repository before giving the final report. To do so, reply with ONLY this JSON
(no report keys) and nothing else:
{"requests": [{"tool": "read", "path": "<repo-relative file>", "start": 1, "end": 200}, ...], "why": "<one line>"}
Tools (up to %(per_round)d requests per round, %(rounds)d round(s) left):
- read {path, start?, end?}: file lines with numbers, at most %(read_lines)d lines per request.
- grep {pattern, path?, glob?}: extended regex over tracked files (git grep -n), at most %(grep_lines)d hits.
- ls {path?}: files and folders under a directory.
- git_log {path?}: the last 15 commits (optionally touching path).
- git_show {rev, path?}: a commit (or one file at that commit), truncated.
- git_blame {path, start, end}: who last changed those lines.
Use them when the diff alone cannot settle a finding: callers of a changed function, the code a test exercises,
the definition of a type or token. Do not request files that are already shown in full above.
When you have enough, reply with the final report JSON instead (it must contain "status").
"""


def protocol_text(rounds_left: int) -> str:
    return EXPLORE_PROTOCOL % {
        "per_round": MAX_REQUESTS_PER_ROUND,
        "rounds": max(0, rounds_left),
        "read_lines": MAX_READ_LINES,
        "grep_lines": MAX_GREP_LINES,
    }


def extract_requests(report: Any) -> list[dict[str, Any]] | None:
    """Return the tool requests when the reply is a request block (and not a final report)."""
    if not isinstance(report, dict) or "status" in report:
        return None
    reqs = report.get("requests")
    if not isinstance(reqs, list):
        return None
    out = [r for r in reqs if isinstance(r, dict) and str(r.get("tool") or "").strip()]
    return out[:MAX_REQUESTS_PER_ROUND] or None


def _diff_header_paths(head: str) -> list[str] | None:
    """Paths in 'diff --git a/X b/Y'; X and Y may contain spaces (quotepath is off), so try every ' b/' split."""
    if '"' in head:
        # 名字里有引号、制表符或反斜杠时 git 会给两个路径加引号
        try:
            tokens = shlex.split(head)
        except ValueError:
            return None  # 拆不开：调用方按敏感处理，宁可多拦
        if len(tokens) != 4 or tokens[:2] != ["diff", "--git"]:
            return None  # 一边带引号一边带空格时拆出来不是两段路径：同样按敏感处理
        return [t[2:] if t[:2] in ("a/", "b/") else t for t in tokens[2:4]]
    if not head.startswith("diff --git a/"):
        return None
    rest = head[len("diff --git a/"):]
    splits = [m.start() for m in re.finditer(r" b/", rest)]
    if not splits:
        return None
    for i in splits:
        if rest[:i] == rest[i + 3:]:
            return [rest[:i]]
    # renames: keep every candidate so a sensitive name on either side is caught
    return [rest[:i] for i in splits] + [rest[i + 3:] for i in splits]


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        raise ValueError(f"expected a line number, got {value!r}") from None


def _truncate(text: str, limit: int = MAX_ITEM_BYTES) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[:limit].decode("utf-8", errors="ignore") + "\n...[truncated]..."


class RepoTools:
    def __init__(
        self,
        root: Path,
        *,
        is_sensitive: Callable[[Path], bool],
        redact: Callable[[str], str],
    ) -> None:
        self.root = root.resolve()
        self._is_sensitive = is_sensitive
        self._redact = redact
        self._is_git = (self.root / ".git").exists() or self._git(["rev-parse", "--is-inside-work-tree"])[0] == 0

    # ---- helpers ----
    def _git(self, args: list[str], timeout: float = 15.0) -> tuple[int, str]:
        try:
            proc = subprocess.run(
                # 固定 a/ b/ 前缀：用户全局配置改了前缀时，敏感补丁过滤照样认得出路径
                ["git", "-c", "core.quotepath=false", "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false", *args],
                cwd=str(self.root),
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
                env={**os.environ, "GIT_PAGER": "cat", "GIT_EXTERNAL_DIFF": ""},
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 1, str(exc)
        return proc.returncode, (proc.stdout if proc.returncode == 0 else (proc.stderr or proc.stdout))

    def _resolve(self, raw: Any, *, must_exist: bool = True, allow_dir: bool = False) -> Path:
        rel = str(raw or ".").strip() or "."
        if "\x00" in rel:
            raise ValueError("invalid path")
        cand = Path(rel)
        if cand.is_absolute():
            cand = cand.resolve()
        else:
            cand = (self.root / cand).resolve()
        if cand != self.root and self.root not in cand.parents:
            raise ValueError(f"path outside the repository: {rel}")
        if cand != self.root and ".git" in cand.relative_to(self.root).parts:
            raise ValueError(f"refusing git internals: {rel}")
        if self._is_sensitive(cand):
            raise ValueError(f"refusing sensitive file: {rel}")
        if must_exist and not cand.exists():
            raise ValueError(f"no such path: {rel}")
        if cand.exists() and cand.is_dir() and not allow_dir:
            raise ValueError(f"is a directory (use ls): {rel}")
        return cand

    def _rel(self, p: Path) -> str:
        return "." if p == self.root else str(p.relative_to(self.root))

    # ---- tools ----
    def read(self, req: dict[str, Any]) -> str:
        p = self._resolve(req.get("path"))
        raw = p.read_bytes()
        if b"\x00" in raw[:4096]:
            raise ValueError("binary file")
        lines = raw.decode("utf-8", errors="replace").splitlines()
        start = max(1, _as_int(req.get("start"), 1))
        end = _as_int(req.get("end"), start + MAX_READ_LINES - 1)
        if not lines:
            return f"{self._rel(p)}: (empty file)"
        if start > len(lines):
            return f"{self._rel(p)} has only {len(lines)} lines; start {start} is past the end"
        end = max(start, min(end, start + MAX_READ_LINES - 1, len(lines)))
        body = "\n".join(f"{i:>5}  {lines[i - 1]}" for i in range(start, end + 1))
        return f"{self._rel(p)} lines {start}-{end} of {len(lines)}\n{body}"

    def grep(self, req: dict[str, Any]) -> str:
        pattern = str(req.get("pattern") or "").strip()
        if not pattern or len(pattern) > 200:
            raise ValueError("pattern required (max 200 chars)")
        target = self._resolve(req.get("path") or ".", allow_dir=True)
        glob = str(req.get("glob") or "").strip()
        spec = self._rel(target)
        if glob:
            if "/" in glob or ".." in glob:
                raise ValueError("glob must be a file-name pattern like *.swift")
            if target.is_dir():
                spec = f"**/{glob}" if spec == "." else f"{spec}/**/{glob}"
        if self._is_git:
            code, out = self._git(["grep", "-n", "-I", "-E", "-e", pattern, "--", f":(glob){spec}" if glob else spec])
            if code not in (0, 1):
                raise ValueError(_truncate(out, 400))
        else:
            out = self._python_grep(pattern, target, glob)
        hits = [ln for ln in out.splitlines() if ln and not self._is_sensitive(self.root / ln.split(":", 1)[0])]
        shown = hits[:MAX_GREP_LINES]
        more = f"\n...({len(hits) - len(shown)} more hits)" if len(hits) > len(shown) else ""
        return f"grep -E {pattern!r} in {spec}: {len(hits)} hit(s)\n" + "\n".join(shown) + more

    def _python_grep(self, pattern: str, target: Path, glob: str) -> str:
        try:
            rx = re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"invalid regex: {exc}") from exc
        files = [target] if target.is_file() else sorted(target.rglob(glob or "*"))
        out: list[str] = []
        for f in files:
            if f.is_symlink() or not f.is_file():
                continue
            real = f.resolve()
            if self.root not in real.parents or self._is_sensitive(f) or self._is_sensitive(real):
                continue
            if any(part.startswith(".") for part in f.relative_to(self.root).parts):
                continue
            try:
                for i, line in enumerate(f.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                    if rx.search(line):
                        out.append(f"{self._rel(f)}:{i}:{line}")
                        if len(out) > MAX_GREP_LINES * 2:
                            return "\n".join(out)
            except OSError:
                continue
        return "\n".join(out)

    def ls(self, req: dict[str, Any]) -> str:
        p = self._resolve(req.get("path") or ".", allow_dir=True)
        if not p.is_dir():
            raise ValueError("not a directory")
        entries = []
        for child in sorted(p.iterdir()):
            if child.name.startswith(".") or self._is_sensitive(child):
                continue
            if child.is_symlink():
                try:
                    real = child.resolve(strict=True)
                except (OSError, RuntimeError):
                    continue  # 断链或循环链接：跳过这一项，不让整次 ls 失败
                if (real != self.root and self.root not in real.parents) or self._is_sensitive(real):
                    continue
                if ".git" in real.relative_to(self.root).parts:
                    continue
            entries.append(child.name + ("/" if child.is_dir() else ""))
        shown = entries[:MAX_LS_ENTRIES]
        more = f"\n...({len(entries) - len(shown)} more)" if len(entries) > len(shown) else ""
        return f"{self._rel(p)}/\n" + "\n".join(shown) + more

    def git_log(self, req: dict[str, Any]) -> str:
        args = ["log", "--oneline", "-n", "15", "--no-color"]
        if req.get("path"):
            args += ["--", self._rel(self._resolve(req.get("path"), must_exist=False, allow_dir=True))]
        code, out = self._git(args)
        if code != 0:
            raise ValueError(_truncate(out, 400))
        return out

    def git_show(self, req: dict[str, Any]) -> str:
        rev = str(req.get("rev") or "HEAD").strip()
        if not _REV_RE.match(rev) or rev.startswith("-") or ".." in rev:
            raise ValueError("invalid rev")
        # 只接受一个提交，不接受直接给对象编号去读任意文件内容
        code, sha = self._git(["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"])
        if code != 0 or not sha.strip():
            raise ValueError("rev must name a single commit")
        sha = sha.strip()
        if req.get("path"):
            rel = self._rel(self._resolve(req.get("path"), must_exist=False))
            if rel == ".":
                raise ValueError("path must be a file")
            code, out = self._git(["show", "--no-color", f"{sha}:./{rel}"])
        else:
            code, out = self._git(["show", "--no-color", "--stat", "--patch", sha, "--", "."])
            out = self._drop_sensitive_patches(out)
        if code != 0:
            raise ValueError(_truncate(out, 400))
        return out

    def _drop_sensitive_patches(self, text: str) -> str:
        """Remove per-file diff blocks whose path is outside the tree or sensitive."""
        parts = re.split(r"(?m)^(?=diff --git )", text)
        kept: list[str] = []
        for part in parts:
            head = part.split("\n", 1)[0]
            paths = _diff_header_paths(head) if head.startswith("diff --git ") else []
            if paths is None or any(self._is_sensitive(self.root / x) for x in paths):
                kept.append(f"{head}\n(sensitive file: patch withheld)\n")
                continue
            kept.append(part)
        return "".join(kept)

    def git_blame(self, req: dict[str, Any]) -> str:
        p = self._resolve(req.get("path"))
        start = max(1, _as_int(req.get("start"), 1))
        end = max(start, min(_as_int(req.get("end"), start + 40), start + 120))
        code, out = self._git(["blame", "--date=short", "-L", f"{start},{end}", "--", self._rel(p)])
        if code != 0:
            raise ValueError(_truncate(out, 400))
        return out

    def run(self, requests: list[dict[str, Any]]) -> tuple[str, list[str]]:
        """Execute one round; return the text to send back and one-line summaries for the caller's log."""
        handlers = {
            "read": self.read,
            "grep": self.grep,
            "ls": self.ls,
            "git_log": self.git_log,
            "git_show": self.git_show,
            "git_blame": self.git_blame,
        }
        parts: list[str] = []
        summary: list[str] = []
        used = 0
        for idx, req in enumerate(requests[:MAX_REQUESTS_PER_ROUND], 1):
            tool = str(req.get("tool") or "").strip()
            label = f"{tool} {req.get('path') or req.get('pattern') or req.get('rev') or ''}".strip()[:120]
            handler = handlers.get(tool)
            try:
                if handler is None:
                    raise ValueError(f"unknown tool {tool!r}")
                # 先打码再截断：截断点不会把一段密钥切成认不出的两半
                body = _truncate(self._redact(handler(req)))
                summary.append(label)
            except (ValueError, TypeError, OSError) as exc:
                body = self._redact(f"ERROR: {exc}")[:400]
                summary.append(f"{label} (error)")
            block = f"### Result {idx}: {label}\n```text\n{body}\n```"
            size = len(block.encode("utf-8"))
            if used + size > MAX_ROUND_BYTES:
                parts.append(f"### Result {idx}: {label}\n(skipped: this round's output budget is used up; ask again next round)")
                continue
            used += size
            parts.append(block)
        return "\n\n".join(parts), summary
