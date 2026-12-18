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

import hashlib
import os
import re
import shlex
import stat
import subprocess
from pathlib import Path
from typing import Any, Callable

MAX_REQUESTS_PER_ROUND = 8
MAX_READ_LINES = 400
MAX_ITEM_BYTES = 40 * 1024
MAX_ROUND_BYTES = 160 * 1024
MAX_GREP_LINES = 120
MAX_LS_ENTRIES = 200
MAX_IMAGES_PER_ROUND = 4
MAX_IMAGE_BYTES = 12 * 1024 * 1024
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".pdf"}
_REV_RE = re.compile(r"^[A-Za-z0-9_.~^/@{}-]{1,80}$")

EXPLORE_PROTOCOL = """\
## Investigating before you answer (read-only repo tools)
You may inspect the repository before giving the final report. To do so, reply with ONLY this JSON
(no report keys) and nothing else:
{"requests": [{"tool": "read", "path": "<repo-relative file>", "start": 1, "end": 200}, ...], "why": "<one line>"}
Tools (up to %(per_round)d requests per round; %(continuation)s):
- read {path, start?, end?}: file lines with numbers, at most %(read_lines)d lines per request.
- grep {pattern, path?, glob?, ignore_case?}: extended regex over tracked and new files (git grep -n), at most %(grep_lines)d hits.
- ls {path?}: files and folders under a directory.
- git_log {path?}: the last 15 commits (optionally touching path).
- git_show {rev, path?}: a commit (or one file at that commit), truncated.
- git_blame {path, start, end}: who last changed those lines.
- diff {path}: the full uncommitted diff of one file (or the whole file if it is new), when the diff above was truncated.
- view {path}: look at an image or PDF in the repo (design mock, asset, saved screenshot); it is attached to the next turn.
%(test_log_line)s%(screenshot_line)sUse them when the diff alone cannot settle a finding: callers of a changed function, the code a test exercises,
the definition of a type or token. Do not request files that are already shown in full above.
When you have enough, reply with the final report JSON instead (it must contain "status").
"""


SCREENSHOT_LINE = (
    "- screenshot {shot, wait?}: capture the app in the iOS Simulator and attach it to the next turn; shot is "
    "'NAME[@light|@dark]: launch args', e.g. 'list-dark@dark: -debugTrips library'; wait = seconds after launch "
    "(default from the run, max 20) for screens that appear after a delay. Ask only for screens the task is about."
)


TEST_LOG_LINE = (
    "- test_log {pattern?, start?, end?}: search the FULL output of the local test command (only its tail is shown "
    "above) with a regex, or read a line range of it."
)


def protocol_text(rounds_left: int | None, *, can_screenshot: bool = False, has_test_log: bool = False) -> str:
    return EXPLORE_PROTOCOL % {
        "per_round": MAX_REQUESTS_PER_ROUND,
        "continuation": (
            "there is no fixed total number of lookup rounds. Continue as long as relevant lookups "
            "yield new evidence and time remains. After two consecutive rounds without new evidence, "
            "report what is still unchecked. The per-round tool count is not a total round limit"
            if rounds_left is None else f"the local manual policy set an explicit limit of {rounds_left} lookup round(s)"
        ),
        "read_lines": MAX_READ_LINES,
        "grep_lines": MAX_GREP_LINES,
        "screenshot_line": (SCREENSHOT_LINE + "\n") if can_screenshot else "",
        "test_log_line": (TEST_LOG_LINE + "\n") if has_test_log else "",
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


def _has_git_part(parts: tuple[str, ...]) -> bool:
    # 苹果磁盘默认不分大小写：.GIT 也是 .git
    return any(p.lower() == ".git" for p in parts)


_NUMBERED_LINE = re.compile(r"^\s*(\d+) {2}(.*)$")
_FILE_LINE = re.compile(r"^(.+?):(\d+):(.*)$")


def describe_request(req: dict[str, Any]) -> str:
    """A bounded label for a pending lookup; the caller redacts it before any output."""
    tool = str(req.get("tool") or "").strip()
    details = [
        f"{key}={str(req[key])[:120]}" for key in
        ("path", "start", "end", "pattern", "glob", "ignore_case", "rev", "shot", "wait")
        if req.get(key) not in (None, "")
    ]
    return " ".join([tool[:40], *details])[:200]


def _evidence_keys(tool: str, body: str, *, image: str = "") -> set[bytes]:
    """Fingerprints of actual delivered evidence, excluding query labels and empty/error messages."""
    if tool in ("view", "screenshot"):
        try:
            with Path(image).open("rb") as fp:
                data = fp.read(MAX_IMAGE_BYTES + 1)
        except OSError:
            return set()
        return {hashlib.sha256(b"image\0" + data).digest()} if 0 < len(data) <= MAX_IMAGE_BYTES else set()

    heading, _, rest = body.partition("\n")
    if tool == "read":
        match = re.fullmatch(r"(.+) lines \d+-\d+ of \d+", heading)
        if not match:
            return set()
        path, lines = match[1], rest.splitlines()
    elif tool in ("grep", "test_log", "ls"):
        path, lines = heading.rstrip("/") if tool == "ls" else "", rest.splitlines()
    else:
        if tool == "diff" and ": no changes against " in heading and not rest:
            return set()
        path, lines = "", body.splitlines()

    keys: set[bytes] = set()
    for line in lines:
        if not line.strip() or line.startswith(("...(", "...[truncated]...")):
            continue
        if tool == "grep":
            match = _FILE_LINE.match(line)
            datum = ("source", match[1], match[2], match[3]) if match else None
        elif tool in ("read", "test_log"):
            match = _NUMBERED_LINE.match(line)
            datum = ("source" if tool == "read" else "test", path, match[1], match[2]) if match else None
        else:
            datum = (tool, path, line)
        if datum and datum[-1].strip():
            keys.add(hashlib.sha256(repr(datum).encode("utf-8")).digest())
    return keys


class RepoTools:
    def __init__(
        self,
        root: Path,
        *,
        is_sensitive: Callable[[Path], bool],
        redact: Callable[[str], str],
        screenshot: Callable[[str, float | None], str] | None = None,
        test_log: Callable[[], str] | None = None,
        diff_base: str = "",
    ) -> None:
        self.root = root.resolve()
        self._is_sensitive = is_sensitive
        self._redact = redact
        self._screenshot = screenshot
        self._test_log = test_log
        self._diff_base = ""
        if diff_base and _REV_RE.match(diff_base) and not diff_base.startswith("-") and ".." not in diff_base:
            code, _ = self._git(["rev-parse", "--verify", "--quiet", f"{diff_base}^{{commit}}"])
            self._diff_base = diff_base if code == 0 else ""  # 不是提交就和打包上下文一样退回 HEAD
        # 这一轮要挂给复审方看的图片（view 与 screenshot 产生），run() 结束时交给调用方
        self.pending_images: list[str] = []
        self.round_evidence: set[bytes] = set()
        self.round_image_evidence: set[bytes] = set()
        self.round_image_labels: list[str] = []
        self.unfulfilled: dict[str, str] = {}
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
                env={k: v for k, v in {**os.environ, "GIT_PAGER": "cat"}.items() if k != "GIT_EXTERNAL_DIFF"},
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
        if cand != self.root and _has_git_part(cand.relative_to(self.root).parts):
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
            # --untracked：还没 git add 的新文件也要搜得到（忽略列表里的照旧不搜）
            flags = ["-i"] if req.get("ignore_case") else []
            code, out = self._git(
                ["grep", "--untracked", "-n", "-I", "-E", *flags, "-e", pattern, "--", f":(glob){spec}" if glob else spec]
            )
            if code not in (0, 1):
                raise ValueError(_truncate(out, 400))
        else:
            out = self._python_grep(pattern, target, glob, bool(req.get("ignore_case")))
        hits = [ln for ln in out.splitlines() if ln and self._hit_allowed(ln.split(":", 1)[0])]
        shown = hits[:MAX_GREP_LINES]
        more = f"\n...({len(hits) - len(shown)} more hits)" if len(hits) > len(shown) else ""
        return f"grep -E {pattern!r} in {spec}: {len(hits)} hit(s)\n" + "\n".join(shown) + more

    def _hit_allowed(self, rel: str) -> bool:
        raw = self.root / rel
        try:
            real = raw.resolve()
        except (OSError, RuntimeError):
            return False
        # 链接指到仓库外或敏感文件的命中一律不给
        inside = real == self.root or self.root in real.parents
        if not inside or _has_git_part(Path(rel).parts) or (real != self.root and _has_git_part(real.relative_to(self.root).parts)):
            return False  # .git 里的东西（含 config 里的令牌）不给
        return not self._is_sensitive(raw) and not self._is_sensitive(real)

    def _python_grep(self, pattern: str, target: Path, glob: str, ignore_case: bool = False) -> str:
        try:
            rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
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
                if _has_git_part(real.relative_to(self.root).parts):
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
            code, out = self._git(["show", "--no-color", "--no-textconv", f"{sha}:./{rel}"])
        else:
            code, out = self._git(["show", "--no-color", "--no-ext-diff", "--no-textconv", "--stat", "--patch", sha, "--", "."])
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

    def diff(self, req: dict[str, Any]) -> str:
        p = self._resolve(req.get("path"), must_exist=False)
        rel = self._rel(p)
        if rel == ".":
            raise ValueError("diff takes one file path")
        base = self._diff_base or "HEAD"
        code, out = self._git(["diff", "--no-color", "--no-ext-diff", "--no-textconv", base, "--", rel])
        if code != 0:
            raise ValueError(_truncate(out, 400))
        if not out.strip():
            code_t, tracked = self._git(["ls-files", "--", rel])
            if code_t == 0 and not tracked.strip() and p.is_file():
                return f"{rel} is a new untracked file; its full content:\n" + self.read({"path": rel, "start": 1, "end": MAX_READ_LINES})
            return f"{rel}: no changes against {base}"
        return out

    def test_log(self, req: dict[str, Any]) -> str:
        if self._test_log is None:
            raise ValueError("no local test command was run in this review")
        lines = self._test_log().splitlines()
        if not lines:
            return "test output is empty"
        pattern = str(req.get("pattern") or "").strip()
        if len(pattern) > 200:
            raise ValueError("pattern too long (max 200 chars)")
        if pattern:
            try:
                rx = re.compile(pattern, re.IGNORECASE)
            except re.error as exc:
                raise ValueError(f"invalid regex: {exc}") from exc
            hits = [f"{i:>6}  {ln}" for i, ln in enumerate(lines, 1) if rx.search(ln)]
            shown = hits[:MAX_GREP_LINES]
            more = f"\n...({len(hits) - len(shown)} more hits)" if len(hits) > len(shown) else ""
            return f"test output ({len(lines)} lines), {len(hits)} hit(s) for {pattern!r}\n" + "\n".join(shown) + more
        start = max(1, _as_int(req.get("start"), max(1, len(lines) - MAX_READ_LINES + 1)))
        if start > len(lines):
            return f"test output has only {len(lines)} lines"
        end = min(len(lines), max(start, _as_int(req.get("end"), start + MAX_READ_LINES - 1)), start + MAX_READ_LINES - 1)
        body = "\n".join(f"{i:>6}  {lines[i - 1]}" for i in range(start, end + 1))
        return f"test output lines {start}-{end} of {len(lines)}\n{body}"

    def view(self, req: dict[str, Any]) -> str:
        p = self._resolve(req.get("path"))
        if p.suffix.lower() not in IMAGE_EXTS:
            raise ValueError(f"view takes images or PDF ({', '.join(sorted(IMAGE_EXTS))}); use read for text")
        st = p.stat()
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("not a regular file")
        if st.st_size > MAX_IMAGE_BYTES:
            raise ValueError("file too large to attach")
        if len(self.pending_images) >= MAX_IMAGES_PER_ROUND:
            raise ValueError(f"at most {MAX_IMAGES_PER_ROUND} images per round; ask again next round")
        self.pending_images.append(str(p))
        return f"{self._rel(p)} will be attached to the next turn (image #{len(self.pending_images)})."

    def screenshot(self, req: dict[str, Any]) -> str:
        if self._screenshot is None:
            raise ValueError("screenshots are not available in this review (no Simulator app configured)")
        if len(self.pending_images) >= MAX_IMAGES_PER_ROUND:
            raise ValueError(f"at most {MAX_IMAGES_PER_ROUND} images per round; ask again next round")
        shot = str(req.get("shot") or "").strip()
        if not shot or len(shot) > 300:
            raise ValueError("shot required, e.g. 'name@dark: -launchArg value'")
        wait: float | None = None
        if req.get("wait") is not None:
            try:
                wait = max(0.5, min(float(req.get("wait")), 20.0))
            except (TypeError, ValueError) as exc:
                raise ValueError("wait must be a number of seconds") from exc
        png = self._screenshot(shot, wait)
        self.pending_images.append(png)
        return f"screenshot {shot.split(':', 1)[0].strip()} will be attached to the next turn (image #{len(self.pending_images)})."

    def run(
        self,
        requests: list[dict[str, Any]],
        *,
        can_start: Callable[[], bool] | None = None,
    ) -> tuple[str, list[str]]:
        """Execute one round; return the text to send back and one-line summaries for the caller's log."""
        self.pending_images = []
        self.round_evidence = set()
        self.round_image_evidence = set()
        self.round_image_labels = []
        handlers = {
            "read": self.read,
            "grep": self.grep,
            "ls": self.ls,
            "git_log": self.git_log,
            "git_show": self.git_show,
            "git_blame": self.git_blame,
            "diff": self.diff,
            "test_log": self.test_log,
            "view": self.view,
            "screenshot": self.screenshot,
        }
        parts: list[str] = []
        summary: list[str] = []
        used = 0
        for idx, req in enumerate(requests[:MAX_REQUESTS_PER_ROUND], 1):
            tool = str(req.get("tool") or "").strip()
            label = f"{tool} {req.get('path') or req.get('pattern') or req.get('rev') or req.get('shot') or ''}".strip()[:120]
            handler = handlers.get(tool)
            detail = self._redact(describe_request(req))
            if can_start is not None and not can_start():
                self.unfulfilled[detail] = "not run: time budget"
                parts.append(f"### Result {idx}: {label}\n(skipped: time budget)")
                continue
            image_before = len(self.pending_images)
            failed = False
            try:
                if handler is None:
                    raise ValueError(f"unknown tool {tool!r}")
                # 先打码再截断：截断点不会把一段密钥切成认不出的两半
                body = _truncate(self._redact(handler(req)))
                summary.append(label)
            except (ValueError, TypeError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                failed = True
                body = self._redact(f"ERROR: {exc}")[:400]
                summary.append(f"{label} (error)")
            block = f"### Result {idx}: {label}\n```text\n{body}\n```"
            size = len(block.encode("utf-8"))
            if used + size > MAX_ROUND_BYTES:
                parts.append(f"### Result {idx}: {label}\n(skipped: this round's output budget is used up; ask again next round)")
                del self.pending_images[image_before:]
                self.unfulfilled[detail] = "output budget"
                continue
            used += size
            parts.append(block)
            if failed:
                self.unfulfilled[detail] = "lookup failed"
                continue
            self.unfulfilled.pop(detail, None)
            image = self.pending_images[image_before] if len(self.pending_images) > image_before else ""
            keys = _evidence_keys(tool, body, image=image)
            if image:
                self.round_image_evidence.update(keys)
                self.round_image_labels.append(detail)
            else:
                self.round_evidence.update(keys)
        # A run has a time budget; also bound diagnostic descriptions from noisy/repeated lookups.
        while len(self.unfulfilled) > 32:
            self.unfulfilled.pop(next(iter(self.unfulfilled)))
        return "\n\n".join(parts), summary
