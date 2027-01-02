"""POSIX shell lexer, command segmenter, and test/commit scope analyzer.

Extracted from `orchestrator/guard.py` in v3.0 M1-2 so the orchestrator state
machine stays focused on session gates (~880 LOC) while shell lexing/parsing
lives in its own self-contained module.
"""

from __future__ import annotations

import os
from pathlib import Path
import re


def _canon_path(raw: str | Path) -> str:
    try:
        return str(Path(raw).expanduser().resolve())
    except OSError:
        return os.path.normpath(os.path.abspath(os.path.expanduser(str(raw))))

_GIT_GLOBAL_VALUE_FLAGS = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
    "--exec-path",
    "--config-env",
}

_GIT_COMMIT_VALUE_FLAGS = {
    "-m",
    "--message",
    "-F",
    "--file",
    "-C",
    "--reuse-message",
    "-c",
    "--reedit-message",
    "--fixup",
    "--squash",
    "-t",
    "--template",
    "--author",
    "--date",
    "--cleanup",
    "--untracked-files",
    "-u",
    "-S",
    "--gpg-sign",
    "--trailer",
    "--pathspec-from-file",
}

_WRAPPER_CMDS = {"env", "command", "exec", "nohup", "time", "sudo", "timeout", "nice"}
_SHELL_CONTROL_PREFIXES = {"if", "then", "else", "elif", "do", "while", "until", "{", "!"}
_NEGATING_OR_COND_PREFIXES = {"!", "if", "elif", "while", "until"}
_SHELL_CMDS = {"sh", "bash", "zsh", "dash", "ksh"}
_DIRECT_TEST_BINS = {"pytest", "jest", "vitest", "mocha", "ctest"}
_PYTHON_BIN_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")


def _lex_shell_tokens(
    raw: str,
    *,
    _heredoc_mode: bool = False,
) -> list[tuple[str, bool, list[str], bool, bool]]:
    """引号、续行、here-document 与嵌套状态栈感知的轻量 shell 词法切分器。

    返回列表元素为 (token, is_operator, substs, is_unquoted_redir, redir_needs_target)：
    1. 单遍词法内按 POSIX 2.2.1 实时跳过单引号与注释之外的未转义 '\\<换行>' 续行符，
       杜绝预扫描状态机与主词法器失步，同时完整识别跨行操作符、关键字与 '$('；
    2. 未加引号的 '(' / ')' 始终作为独立单字符操作符发出，绝不与相邻 ';&|' 或 '((' / '))' 粘连；
    3. 仅当紧邻前一个 '>' / '<' 为未加引号重定向字符时，才将 '&' / '|' 视为重定向（如 2>&1 / >&2 / <&0 / >|）；
       '&>' / '&>>' 亦标记为未加引号重定向词元，防止吞掉引号/转义后的后台符 '&'；
    4. 支持 POSIX here-document（<< / <<- 与带引号/不带引号分隔符）：在换行后消费文档体直至分隔符行，
       未加引号文档体内的 $(...) / `...` 仍会被提取为真实命令替换，而文档体内的单双引号不会污染后续命令；
    5. 直接在状态栈进入真实激活的 $(...) 或反引号时采集顶层命令替换载荷（单引号或转义 \\$ 绝不采集），
       并在 subst 内区分命令位（subst_cmd_pos）与词首注释位（subst_word_start），精确匹配
       case <subj> in pat) ... ;; esac，防止普通参数中的 case/esac 或未配对 ')' 破坏状态栈。
    """
    out: list[tuple[str, bool, list[str], bool, bool]] = []
    buf: list[str] = []
    word_substs: list[str] = []
    subst_buf: list[str] = []
    has_word = False
    is_redir_word = False
    redir_needs_target = False
    word_is_unquoted_digits = True
    last_was_unquoted_redir = False
    subst_word_start = True
    subst_cmd_pos = True
    expect_heredoc_delim = False
    expect_heredoc_strip_tabs = False
    heredoc_delim_quoted = False
    expect_heredoc_orig_idx = -1
    pending_heredocs: list[tuple[str, bool, bool, int]] = []
    subst_expect_hd_delim = False
    subst_hd_strip_tabs = False
    subst_hd_delim_started = False
    subst_hd_quote = ""
    subst_hd_was_quoted = False
    subst_hd_delim_buf: list[str] = []
    subst_pending_heredocs: list[tuple[str, bool]] = []
    subst_func_name_stage = 0
    # 帧类型: 'single' | 'double' | 'subst' | 'subst_paren' | 'subst_paren_empty' | 'backtick'
    #       | 'subst_case_subj_wait' | 'subst_case_subj_word' | 'subst_case_in' | 'subst_case_pat' | 'subst_case_body'
    stack: list[str] = []
    n = len(raw)
    i = 0

    _SUBST_CODE_FRAMES = {
        "subst",
        "subst_paren",
        "subst_paren_empty",
        "subst_case_subj_wait",
        "subst_case_subj_word",
        "subst_case_in",
        "subst_case_pat",
        "subst_case_body",
    }
    _SUBST_FRAMES = _SUBST_CODE_FRAMES | {"backtick"}
    _SUBST_CMD_INTRO_KWS = ("if", "then", "else", "elif", "do", "while", "until", "{", "!")

    def _skip_line_cont(pos: int) -> int:
        while pos + 1 < n and raw[pos] == "\\" and raw[pos + 1] == "\n":
            pos += 2
        return pos

    def _peek_char(pos: int) -> tuple[str, int]:
        p = _skip_line_cont(pos)
        if p >= n:
            return "", n
        return raw[p], p

    def _match_kw_cont(pos: int, kw: str) -> int:
        p = pos
        for expected in kw:
            c, p = _peek_char(p)
            if c != expected:
                return -1
            p += 1
        nxt_c, _ = _peek_char(p)
        if not nxt_c or nxt_c in {" ", "\t", "\r", "\n", ";", "&", "|", "(", ")", "<", ">"}:
            return p
        return -1

    def _flush() -> None:
        nonlocal has_word, is_redir_word, redir_needs_target, word_is_unquoted_digits, last_was_unquoted_redir
        nonlocal expect_heredoc_delim, expect_heredoc_strip_tabs, heredoc_delim_quoted, expect_heredoc_orig_idx
        if has_word:
            tok_text = "".join(buf)
            if expect_heredoc_delim:
                pending_heredocs.append((tok_text, expect_heredoc_strip_tabs, heredoc_delim_quoted, expect_heredoc_orig_idx))
                expect_heredoc_delim = False
                expect_heredoc_strip_tabs = False
                heredoc_delim_quoted = False
                expect_heredoc_orig_idx = -1
            out.append((tok_text, False, list(word_substs), is_redir_word, is_redir_word and redir_needs_target))
            buf.clear()
            word_substs.clear()
            has_word = False
            is_redir_word = False
            redir_needs_target = False
            word_is_unquoted_digits = True
        last_was_unquoted_redir = False

    def _finish_subst_if_exited(was_in_subst: bool) -> None:
        nonlocal subst_expect_hd_delim, subst_hd_strip_tabs, subst_hd_delim_started, subst_hd_quote, subst_hd_was_quoted, subst_func_name_stage
        if was_in_subst and not any(f in _SUBST_FRAMES for f in stack):
            payload = "".join(subst_buf).strip()
            subst_buf.clear()
            subst_expect_hd_delim = False
            subst_hd_strip_tabs = False
            subst_hd_delim_started = False
            subst_hd_quote = ""
            subst_hd_was_quoted = False
            subst_hd_delim_buf.clear()
            subst_pending_heredocs.clear()
            subst_func_name_stage = 0
            if payload and payload not in word_substs:
                word_substs.append(payload)

    while i < n:
        ch = raw[i]
        top = stack[-1] if stack else ""
        in_subst = any(f in _SUBST_FRAMES for f in stack)

        if top == "single":
            if ch == "'":
                stack.pop()
                if in_subst:
                    buf.append(ch)
                    subst_buf.append(ch)
            else:
                buf.append(ch)
                if in_subst:
                    subst_buf.append(ch)
            last_was_unquoted_redir = False
            i += 1
            continue

        # 单引号之外的未转义 \<换行> 按 POSIX 2.2.1 实时移除（注释内及 $(...) 单引号 here-doc 分隔符内不经过此处）
        if (
            ch == "\\"
            and i + 1 < n
            and raw[i + 1] == "\n"
            and not (top in _SUBST_CODE_FRAMES and subst_expect_hd_delim and subst_hd_quote == "'")
        ):
            i += 2
            continue

        if top == "double":
            last_was_unquoted_redir = False
            if ch == "\\" and i + 1 < n:
                nxt = raw[i + 1]
                if in_subst:
                    buf.append(ch)
                    buf.append(nxt)
                    subst_buf.append(ch)
                    subst_buf.append(nxt)
                elif nxt in {'"', "\\", "$", "`"}:
                    buf.append(nxt)
                else:
                    buf.append(ch)
                    buf.append(nxt)
                i += 2
                continue
            if ch == "$":
                nxt_ch, nxt_pos = _peek_char(i + 1)
                if nxt_ch == "(":
                    stack.append("subst")
                    buf.append("$(")
                    if in_subst:
                        subst_buf.append("$(")
                    else:
                        subst_buf.clear()
                    subst_word_start = True
                    subst_cmd_pos = True
                    has_word = True
                    i = nxt_pos + 1
                    continue
            if ch == "`":
                stack.append("backtick")
                buf.append(ch)
                if in_subst:
                    subst_buf.append(ch)
                else:
                    subst_buf.clear()
                has_word = True
                i += 1
                continue
            if ch == '"':
                stack.pop()
                if in_subst:
                    buf.append(ch)
                    subst_buf.append(ch)
            else:
                buf.append(ch)
                if in_subst:
                    subst_buf.append(ch)
            i += 1
            continue

        if top == "backtick":
            last_was_unquoted_redir = False
            buf.append(ch)
            has_word = True
            if ch == "\\" and i + 1 < n:
                nxt = raw[i + 1]
                buf.append(nxt)
                outer_in_subst = any(f in _SUBST_FRAMES for f in stack[:-1])
                if outer_in_subst:
                    subst_buf.append(ch)
                    subst_buf.append(nxt)
                else:
                    in_double_parent = len(stack) >= 2 and stack[-2] == "double"
                    unescape_chars = {"`", "\\", "$", '"'} if in_double_parent else {"`", "\\", "$"}
                    if nxt in unescape_chars:
                        subst_buf.append(nxt)
                    else:
                        subst_buf.append(ch)
                        subst_buf.append(nxt)
                i += 2
                continue
            if ch == "`":
                stack.pop()
                if any(f in _SUBST_FRAMES for f in stack):
                    subst_buf.append(ch)
                else:
                    _finish_subst_if_exited(True)
            else:
                subst_buf.append(ch)
            i += 1
            continue

        if top in _SUBST_CODE_FRAMES:
            last_was_unquoted_redir = False
            # 处理 $(...) 内部已登记的 << / <<- here-document 分隔符采集，支持带引号/含元字符分隔符，防止文档体内 ')' 或引号提前闭合 $(...)
            if subst_expect_hd_delim:
                if subst_hd_quote:
                    has_word = True
                    if subst_hd_quote == '"' and ch == "\\" and i + 1 < n:
                        nxt = raw[i + 1]
                        buf.append(ch)
                        buf.append(nxt)
                        subst_buf.append(ch)
                        subst_buf.append(nxt)
                        if nxt in {'"', "\\", "$", "`"}:
                            subst_hd_delim_buf.append(nxt)
                        else:
                            subst_hd_delim_buf.append(ch)
                            subst_hd_delim_buf.append(nxt)
                        i += 2
                        continue
                    if ch == subst_hd_quote:
                        buf.append(ch)
                        subst_buf.append(ch)
                        subst_hd_quote = ""
                        i += 1
                        continue
                    buf.append(ch)
                    subst_buf.append(ch)
                    subst_hd_delim_buf.append(ch)
                    i += 1
                    continue
                if not subst_hd_delim_started and ch in {" ", "\t", "\r"}:
                    buf.append(ch)
                    subst_buf.append(ch)
                    has_word = True
                    i += 1
                    continue
                if ch in {" ", "\t", "\r", "\n", ";", "&", "|", "(", ")", "<", ">"}:
                    if subst_hd_delim_started:
                        delim_str = "".join(subst_hd_delim_buf)
                        if delim_str or subst_hd_was_quoted:
                            subst_pending_heredocs.append((delim_str, subst_hd_strip_tabs))
                    subst_expect_hd_delim = False
                    subst_hd_strip_tabs = False
                    subst_hd_delim_started = False
                    subst_hd_quote = ""
                    subst_hd_was_quoted = False
                    subst_hd_delim_buf.clear()
                    # 当前分隔字符交由下方常规逻辑继续处理
                else:
                    subst_hd_delim_started = True
                    has_word = True
                    if ch == "\\" and i + 1 < n:
                        nxt = raw[i + 1]
                        buf.append(ch)
                        buf.append(nxt)
                        subst_buf.append(ch)
                        subst_buf.append(nxt)
                        subst_hd_delim_buf.append(nxt)
                        i += 2
                        continue
                    if ch in {"'", '"'}:
                        buf.append(ch)
                        subst_buf.append(ch)
                        subst_hd_quote = ch
                        subst_hd_was_quoted = True
                        i += 1
                        continue
                    buf.append(ch)
                    subst_buf.append(ch)
                    subst_hd_delim_buf.append(ch)
                    i += 1
                    continue
            if ch == "#" and subst_word_start:
                while i < n and raw[i] != "\n":
                    buf.append(raw[i])
                    subst_buf.append(raw[i])
                    i += 1
                has_word = True
                continue
            if top == "subst_paren_empty" and ch not in {" ", "\t", "\r", "\n", ")"}:
                stack[-1] = "subst_paren"
                top = "subst_paren"
            if subst_func_name_stage == 1:
                if ch in {" ", "\t", "\r"}:
                    pass
                elif ch in {"{", "(", ";", "&", "|", "\n", ")"}:
                    subst_func_name_stage = 0
                else:
                    subst_func_name_stage = 2
            elif subst_func_name_stage == 2:
                if ch in {" ", "\t", "\r"}:
                    subst_func_name_stage = 0
                    subst_cmd_pos = True
                elif ch in {"{", "(", ";", "&", "|", "\n", ")"}:
                    subst_func_name_stage = 0
                    if ch in {"{", "("}:
                        subst_cmd_pos = True
            if top == "subst_case_subj_word" and ch in {" ", "\t", "\r", "\n"}:
                stack[-1] = "subst_case_in"
                buf.append(ch)
                subst_buf.append(ch)
                has_word = True
                subst_word_start = True
                i += 1
                continue
            if top == "subst_case_in" and subst_word_start:
                end_in = _match_kw_cont(i, "in")
                if end_in >= 0:
                    buf.append("in")
                    subst_buf.append("in")
                    has_word = True
                    stack[-1] = "subst_case_pat"
                    subst_word_start = True
                    subst_cmd_pos = True
                    i = end_in
                    continue
            if top == "subst_case_subj_wait" and ch not in {" ", "\t", "\r", "\n"}:
                stack[-1] = "subst_case_subj_word"
                top = "subst_case_subj_word"
            # 识别 $(...) 内命令位上的 case <subj> in pat) ... ;; esac 与 function <name>
            if subst_word_start and subst_func_name_stage == 0:
                if subst_cmd_pos and top in {"subst", "subst_paren", "subst_paren_empty", "subst_case_body"}:
                    end_fn = _match_kw_cont(i, "function")
                    if end_fn >= 0:
                        buf.append("function")
                        subst_buf.append("function")
                        has_word = True
                        subst_word_start = False
                        subst_cmd_pos = True
                        subst_func_name_stage = 1
                        i = end_fn
                        continue
                    end_case = _match_kw_cont(i, "case")
                    if end_case >= 0:
                        buf.append("case")
                        subst_buf.append("case")
                        has_word = True
                        stack.append("subst_case_subj_wait")
                        subst_word_start = False
                        subst_cmd_pos = False
                        i = end_case
                        continue
                if (top == "subst_case_pat") or (top == "subst_case_body" and subst_cmd_pos):
                    end_esac = _match_kw_cont(i, "esac")
                    if end_esac >= 0:
                        buf.append("esac")
                        subst_buf.append("esac")
                        has_word = True
                        stack.pop()
                        subst_word_start = False
                        subst_cmd_pos = False
                        i = end_esac
                        continue
                if subst_cmd_pos and top in {"subst", "subst_paren", "subst_paren_empty", "subst_case_body"}:
                    matched_intro = False
                    for kw in _SUBST_CMD_INTRO_KWS:
                        end_kw = _match_kw_cont(i, kw)
                        if end_kw >= 0:
                            buf.append(kw)
                            subst_buf.append(kw)
                            has_word = True
                            subst_word_start = False
                            subst_cmd_pos = True
                            i = end_kw
                            matched_intro = True
                            break
                    if matched_intro:
                        continue
            if top == "subst_case_body" and ch == ";":
                nxt_ch, nxt_pos = _peek_char(i + 1)
                if nxt_ch in {";", "&"}:
                    sep = ";" + nxt_ch
                    adv_pos = nxt_pos + 1
                    if sep == ";;":
                        third_ch, third_pos = _peek_char(adv_pos)
                        if third_ch == "&":
                            sep = ";;&"
                            adv_pos = third_pos + 1
                    buf.append(sep)
                    subst_buf.append(sep)
                    has_word = True
                    stack[-1] = "subst_case_pat"
                    subst_word_start = True
                    subst_cmd_pos = True
                    i = adv_pos
                    continue
            buf.append(ch)
            has_word = True
            if ch == "\\" and i + 1 < n:
                buf.append(raw[i + 1])
                subst_buf.append(ch)
                subst_buf.append(raw[i + 1])
                subst_word_start = False
                subst_cmd_pos = False
                i += 2
                continue
            if ch == "'":
                stack.append("single")
                subst_buf.append(ch)
                subst_word_start = False
                subst_cmd_pos = False
            elif ch == '"':
                stack.append("double")
                subst_buf.append(ch)
                subst_word_start = False
                subst_cmd_pos = False
            elif ch == "`":
                stack.append("backtick")
                subst_buf.append(ch)
                subst_word_start = False
                subst_cmd_pos = False
            elif ch == "$":
                nxt_ch, nxt_pos = _peek_char(i + 1)
                if nxt_ch == "(":
                    buf.append("(")
                    subst_buf.append("$(")
                    stack.append("subst")
                    subst_word_start = True
                    subst_cmd_pos = True
                    i = nxt_pos + 1
                    continue
                subst_buf.append(ch)
                subst_word_start = False
                subst_cmd_pos = False
            elif ch == "(":
                if top != "subst_case_pat":
                    stack.append("subst_paren_empty")
                subst_buf.append(ch)
                subst_word_start = True
                subst_cmd_pos = True
                subst_func_name_stage = 0
            elif ch == ")":
                if top == "subst_case_pat":
                    stack[-1] = "subst_case_body"
                    subst_buf.append(ch)
                    subst_word_start = True
                    subst_cmd_pos = True
                else:
                    popped = stack.pop()
                    if any(f in _SUBST_FRAMES for f in stack):
                        subst_buf.append(ch)
                    else:
                        _finish_subst_if_exited(True)
                    subst_word_start = popped in {"subst_paren", "subst_paren_empty"}
                    subst_cmd_pos = popped == "subst_paren_empty"
                subst_func_name_stage = 0
            elif ch == "<":
                nxt_ch, nxt_pos = _peek_char(i + 1)
                if nxt_ch == "<":
                    third_ch, third_pos = _peek_char(nxt_pos + 1)
                    if third_ch != "<":
                        buf.append("<")
                        subst_buf.append("<<")
                        s_strip = False
                        i = nxt_pos + 1
                        if third_ch == "-":
                            buf.append("-")
                            subst_buf.append("-")
                            s_strip = True
                            i = third_pos + 1
                        subst_expect_hd_delim = True
                        subst_hd_strip_tabs = s_strip
                        subst_hd_delim_started = False
                        subst_hd_quote = ""
                        subst_hd_was_quoted = False
                        subst_hd_delim_buf.clear()
                        subst_word_start = False
                        subst_cmd_pos = False
                        continue
                subst_buf.append(ch)
                subst_word_start = False
                subst_cmd_pos = False
            elif ch in {";", "&", "|", "\n"}:
                subst_buf.append(ch)
                subst_word_start = True
                subst_cmd_pos = True
                if ch == "\n" and subst_pending_heredocs:
                    i += 1
                    cur_s_hds = list(subst_pending_heredocs)
                    subst_pending_heredocs.clear()
                    for sh_delim, sh_strip_tabs in cur_s_hds:
                        while i < n:
                            line_end = raw.find("\n", i)
                            if line_end < 0:
                                line = raw[i:]
                                raw_chunk = line
                                i = n
                            else:
                                line = raw[i:line_end]
                                raw_chunk = line + "\n"
                                i = line_end + 1
                            buf.append(raw_chunk)
                            subst_buf.append(raw_chunk)
                            line_check = line.rstrip("\r")
                            if sh_strip_tabs:
                                line_check = line_check.lstrip("\t")
                            if line_check == sh_delim:
                                break
                    continue
            elif ch in {" ", "\t", "\r"}:
                subst_buf.append(ch)
                subst_word_start = True
            else:
                subst_buf.append(ch)
                subst_word_start = False
                subst_cmd_pos = False
            i += 1
            continue

        # 未加引号 here-document 文档体模式：仅识别未转义的 $(...) 与 `...`，其余引号/注释/分隔符均按普通文本忽略
        if _heredoc_mode:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "$":
                nxt_ch, nxt_pos = _peek_char(i + 1)
                if nxt_ch == "(":
                    stack.append("subst")
                    subst_buf.clear()
                    subst_word_start = True
                    subst_cmd_pos = True
                    has_word = True
                    is_redir_word = True
                    i = nxt_pos + 1
                    continue
            if ch == "`":
                stack.append("backtick")
                subst_buf.clear()
                has_word = True
                is_redir_word = True
                i += 1
                continue
            i += 1
            continue

        # 顶层未加引号状态
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if expect_heredoc_delim:
                heredoc_delim_quoted = True
            buf.append(nxt)
            has_word = True
            redir_needs_target = False
            word_is_unquoted_digits = False
            last_was_unquoted_redir = False
            i += 2
            continue
        if ch == "'":
            if expect_heredoc_delim:
                heredoc_delim_quoted = True
            stack.append("single")
            has_word = True
            redir_needs_target = False
            word_is_unquoted_digits = False
            last_was_unquoted_redir = False
            i += 1
            continue
        if ch == '"':
            if expect_heredoc_delim:
                heredoc_delim_quoted = True
            stack.append("double")
            has_word = True
            redir_needs_target = False
            word_is_unquoted_digits = False
            last_was_unquoted_redir = False
            i += 1
            continue
        if ch == "`":
            stack.append("backtick")
            buf.append(ch)
            subst_buf.clear()
            has_word = True
            redir_needs_target = False
            word_is_unquoted_digits = False
            last_was_unquoted_redir = False
            i += 1
            continue
        if ch == "$":
            nxt_ch, nxt_pos = _peek_char(i + 1)
            if nxt_ch == "(":
                stack.append("subst")
                buf.append("$(")
                subst_buf.clear()
                subst_word_start = True
                subst_cmd_pos = True
                has_word = True
                redir_needs_target = False
                word_is_unquoted_digits = False
                last_was_unquoted_redir = False
                i = nxt_pos + 1
                continue
            if nxt_ch in {"'", '"'}:
                # POSIX/bash ANSI-C ($'...') or locale ($"...") quoting: drop leading '$'
                i = nxt_pos
                continue
        if ch == "#" and not has_word:
            while i < n and raw[i] != "\n":
                i += 1
            last_was_unquoted_redir = False
            continue
        if ch in {" ", "\t", "\r"}:
            _flush()
            i += 1
            continue
        if ch in {"\n", "(", ")", ";"}:
            _flush()
            out.append((ch, True, [], False, False))
            i += 1
            if ch == "\n" and pending_heredocs:
                # 按 FIFO 顺序消费当前行登记的 POSIX here-document 文档体，并把提取到的命令替换直接挂回对应的 '<<'/'<<-' 词元
                cur_heredocs = list(pending_heredocs)
                pending_heredocs.clear()
                for hd_delim, hd_strip_tabs, hd_quoted, hd_orig_idx in cur_heredocs:
                    hd_lines: list[str] = []
                    while i < n:
                        line_end = raw.find("\n", i)
                        if line_end < 0:
                            line = raw[i:]
                            i = n
                        else:
                            line = raw[i:line_end]
                            i = line_end + 1
                        line_check = line.rstrip("\r")
                        if hd_strip_tabs:
                            line_check = line_check.lstrip("\t")
                        if line_check == hd_delim:
                            break
                        hd_lines.append(line + "\n")
                    if not hd_quoted and hd_lines:
                        hd_body = "".join(hd_lines)
                        hd_lexed = _lex_shell_tokens(hd_body, _heredoc_mode=True)
                        hd_substs: list[str] = []
                        for _t, _op, _ss, _ir, _nt in hd_lexed:
                            for s in _ss:
                                if s and s not in hd_substs:
                                    hd_substs.append(s)
                        if hd_substs:
                            if 0 <= hd_orig_idx < len(out):
                                orig_tok, orig_op, orig_ss, orig_ir, orig_nt = out[hd_orig_idx]
                                merged_ss = list(orig_ss)
                                for s in hd_substs:
                                    if s not in merged_ss:
                                        merged_ss.append(s)
                                out[hd_orig_idx] = (orig_tok, orig_op, merged_ss, orig_ir, orig_nt)
                            else:
                                out.append(("", False, hd_substs, True, False))
            continue
        if ch == "&":
            # 仅当紧邻前一个字符是未加引号的 '>' / '<'（如 2>&1 / >&2 / <&0）时才作为重定向并入
            if last_was_unquoted_redir:
                buf.append(ch)
                has_word = True
                redir_needs_target = True
                word_is_unquoted_digits = False
                last_was_unquoted_redir = False
                i += 1
                continue
            nxt_ch, nxt_pos = _peek_char(i + 1)
            # 重定向 &> / &>> 不是后台操作符
            if nxt_ch == ">":
                _flush()
                buf.append("&>")
                is_redir_word = True
                redir_needs_target = True
                word_is_unquoted_digits = False
                has_word = True
                i = nxt_pos + 1
                third_ch, third_pos = _peek_char(i)
                if third_ch == ">":
                    buf.append(">")
                    i = third_pos + 1
                continue
            _flush()
            if nxt_ch == "&":
                out.append(("&&", True, [], False, False))
                i = nxt_pos + 1
            else:
                out.append(("&", True, [], False, False))
                i += 1
            continue
        if ch == "|":
            # POSIX 覆写重定向 >| 不是管道操作符
            if last_was_unquoted_redir and buf and buf[-1] == ">":
                buf.append(ch)
                has_word = True
                redir_needs_target = True
                word_is_unquoted_digits = False
                last_was_unquoted_redir = False
                i += 1
                continue
            _flush()
            nxt_ch, nxt_pos = _peek_char(i + 1)
            if nxt_ch == "|":
                out.append(("||", True, [], False, False))
                i = nxt_pos + 1
            else:
                out.append(("|", True, [], False, False))
                i += 1
            continue
        if ch in {">", "<"}:
            # 检测 POSIX here-document '<<' / '<<-'（排除 here-string '<<<'）
            if ch == "<" and not last_was_unquoted_redir:
                nxt_ch, nxt_pos = _peek_char(i + 1)
                if nxt_ch == "<":
                    third_ch, third_pos = _peek_char(nxt_pos + 1)
                    if third_ch != "<":
                        if not has_word or (bool(buf) and word_is_unquoted_digits):
                            is_redir_word = True
                        elif not is_redir_word:
                            _flush()
                            is_redir_word = True
                        buf.append("<<")
                        strip_tabs = False
                        i = nxt_pos + 1
                        if third_ch == "-":
                            buf.append("-")
                            strip_tabs = True
                            i = third_pos + 1
                        has_word = True
                        redir_needs_target = True
                        word_is_unquoted_digits = False
                        last_was_unquoted_redir = False
                        _flush()
                        expect_heredoc_delim = True
                        expect_heredoc_strip_tabs = strip_tabs
                        heredoc_delim_quoted = False
                        expect_heredoc_orig_idx = len(out) - 1
                        continue
            if not has_word or (bool(buf) and word_is_unquoted_digits):
                is_redir_word = True
            elif not is_redir_word:
                # 紧贴在普通词元后的未加引号重定向（如 foo>/dev/null 或 "0">/dev/null）：先刷出前词元，再开启重定向词元
                _flush()
                is_redir_word = True
            buf.append(ch)
            has_word = True
            redir_needs_target = True
            word_is_unquoted_digits = False
            last_was_unquoted_redir = True
            i += 1
            continue

        buf.append(ch)
        has_word = True
        redir_needs_target = False
        if not ch.isdigit():
            word_is_unquoted_digits = False
        last_was_unquoted_redir = False
        i += 1

    if subst_buf:
        payload = "".join(subst_buf).strip()
        if payload and payload not in word_substs:
            word_substs.append(payload)
        subst_buf.clear()
    _flush()
    return out


def _split_command_segments_with_ops(command: str) -> list[tuple[str, list[str]]]:
    """引号感知地按 shell 控制分隔符（&&, ||, ;, |, &, 换行）切分命令，保留紧邻分隔符并跳过重定向。"""
    raw = str(command or "").strip()
    if not raw:
        return []
    lexed = _lex_shell_tokens(raw)

    segments: list[tuple[str, list[str]]] = []
    cur: list[str] = []
    prev_op = ""
    saw_redir = False
    skip_next_redir_target = False
    for tok, is_op, _substs, is_redir, needs_target in lexed:
        if is_op and tok in {"(", ")"}:
            skip_next_redir_target = False
            if cur:
                segments.append((prev_op, cur))
                cur = []
            elif saw_redir and prev_op:
                segments.append((prev_op, []))
            saw_redir = False
            prev_op = ""
            continue
        if is_op:
            skip_next_redir_target = False
            if cur:
                segments.append((prev_op, cur))
                cur = []
                saw_redir = False
                prev_op = tok
            elif saw_redir and prev_op:
                segments.append((prev_op, []))
                saw_redir = False
                prev_op = tok
            elif tok == "\n" and prev_op in {"&&", "||", "|", "&", ";"}:
                pass
            else:
                saw_redir = False
                prev_op = tok
        else:
            if is_redir:
                saw_redir = True
                skip_next_redir_target = needs_target
                continue
            if skip_next_redir_target:
                skip_next_redir_target = False
                continue
            cur.append(tok)
    if cur:
        segments.append((prev_op, cur))
    elif saw_redir and prev_op:
        segments.append((prev_op, []))
    return segments


def _unwrap_command_tokens(tokens: list[str]) -> list[str]:
    """剥离前导环境变量赋值与常见包装命令（env/command/exec/nohup/time/sudo/timeout/nice）。"""
    toks = list(tokens)
    for _ in range(10):
        idx = 0
        while idx < len(toks) and "=" in toks[idx] and not toks[idx].startswith("-"):
            idx += 1
        toks = toks[idx:]
        if not toks:
            return []
        head = Path(toks[0]).name.lower()
        if head not in _WRAPPER_CMDS:
            return toks
        rest = toks[1:]
        if head == "env":
            i = 0
            split_tokens: list[str] = []
            while i < len(rest):
                t = rest[i]
                if t == "--":
                    i += 1
                    break
                if t == "-S" and i + 1 < len(rest):
                    split_tokens = [
                        tok for tok, is_op, _s, _r, _n in _lex_shell_tokens(rest[i + 1])
                        if not is_op and tok
                    ]
                    i += 2
                    break
                if t.startswith("--split-string="):
                    payload = t[len("--split-string="):]
                    split_tokens = [
                        tok for tok, is_op, _s, _r, _n in _lex_shell_tokens(payload)
                        if not is_op and tok
                    ]
                    i += 1
                    break
                if t in {"-u", "-C"}:
                    i += 2
                    continue
                if t.startswith("-") or ("=" in t and not t.startswith("-")):
                    i += 1
                    continue
                break
            toks = split_tokens + rest[i:]
        elif head == "sudo":
            i = 0
            while i < len(rest):
                t = rest[i]
                if t == "--":
                    i += 1
                    break
                if t in {"-u", "-g", "-C", "-p", "-h", "-r", "-t"}:
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                break
            toks = rest[i:]
        elif head == "timeout":
            i = 0
            while i < len(rest) and rest[i].startswith("-"):
                if rest[i] in {"-s", "-k"}:
                    i += 2
                else:
                    i += 1
            if i < len(rest):
                i += 1  # skip duration arg
            toks = rest[i:]
        elif head == "nice":
            i = 0
            while i < len(rest) and rest[i].startswith("-"):
                if rest[i] == "-n":
                    i += 2
                else:
                    i += 1
            toks = rest[i:]
        elif head == "exec":
            i = 0
            while i < len(rest) and rest[i].startswith("-"):
                if rest[i] == "-a":
                    i += 2
                else:
                    i += 1
            toks = rest[i:]
        else:
            # command / nohup / time
            i = 0
            while i < len(rest) and rest[i].startswith("-"):
                if rest[i] == "--":
                    i += 1
                    break
                i += 1
            toks = rest[i:]
    return toks


def _extract_shell_c_payload(tokens: list[str]) -> str | None:
    """检测 sh -c '...' / bash -lc '...' / bash -c -- '...' / bash -co pipefail '...' 形式，提取内层命令字符串。"""
    if len(tokens) < 3:
        return None
    head = Path(tokens[0]).name.lower()
    if head not in _SHELL_CMDS:
        return None
    i = 1
    saw_c = False
    while i < len(tokens):
        tok = tokens[i]
        if tok in {"--", "-"}:
            if saw_c:
                return tokens[i + 1] if i + 1 < len(tokens) else None
            return None
        if tok in {"--rcfile", "--init-file"}:
            i += 2
            continue
        if tok.startswith("--"):
            i += 1
            continue
        if len(tok) > 1 and tok[0] in {"-", "+"}:
            flags = tok[1:]
            if head in {"zsh", "ksh"}:
                opt_args = 0
                for idx, ch in enumerate(flags):
                    if ch == "o":
                        if idx == len(flags) - 1:
                            opt_args = 1
                        break
                    if tok[0] == "-" and ch == "c":
                        saw_c = True
                i += 1 + opt_args
                continue
            if tok[0] == "-" and "c" in flags:
                saw_c = True
            opt_args = sum(1 for ch in flags if ch in {"o", "O"})
            i += 1 + opt_args
            continue
        return tok if saw_c else None
    return None


def _strip_shell_prefixes(tokens: list[str]) -> tuple[list[str], bool]:
    """剥离命令段前导 shell 控制关键字/函数声明/分组/取反前缀，返回 (剩余词元, 是否含取反或条件前缀)。"""
    idx = 0
    saw_neg_or_cond = False
    while idx < len(tokens):
        tk = tokens[idx]
        if tk == "function":
            saw_neg_or_cond = True
            idx += 1
            if idx < len(tokens) and tokens[idx] not in _SHELL_CONTROL_PREFIXES:
                idx += 1
            continue
        if tk in _SHELL_CONTROL_PREFIXES:
            if tk in _NEGATING_OR_COND_PREFIXES:
                saw_neg_or_cond = True
            idx += 1
            continue
        break
    return tokens[idx:], saw_neg_or_cond


def _tokens_contain_git_commit(tokens: list[str]) -> bool:
    stripped, _ = _strip_shell_prefixes(tokens)
    unwrapped = _unwrap_command_tokens(stripped)
    if not unwrapped:
        return False
    cmd_name = Path(unwrapped[0]).name.lower()
    if cmd_name != "git":
        return False
    rest = unwrapped[1:]
    sub_idx = 0
    while sub_idx < len(rest):
        tok = rest[sub_idx]
        if tok in _GIT_GLOBAL_VALUE_FLAGS:
            sub_idx += 2
            continue
        if tok.startswith("-"):
            sub_idx += 1
            continue
        if tok != "commit":
            return False
        commit_args = rest[sub_idx + 1 :]
        arg_idx = 0
        while arg_idx < len(commit_args):
            a = commit_args[arg_idx]
            if a == "--":
                break
            if a in _GIT_COMMIT_VALUE_FLAGS:
                arg_idx += 2
                continue
            if a in {"--dry-run", "--help", "-h"}:
                return False
            arg_idx += 1
        return True
    return False


def _extract_leading_env_vars(tokens: list[str]) -> dict[str, str]:
    """提取命令前导环境变量赋值（穿透 env/sudo/timeout/nice/nohup/time/command/exec 等包装命令），用于识别 GIT_DIR / GIT_WORK_TREE。"""
    env_map: dict[str, str] = {}
    stripped, _ = _strip_shell_prefixes(tokens)
    toks = list(stripped)
    for _ in range(10):
        idx = 0
        while idx < len(toks) and "=" in toks[idx] and not toks[idx].startswith("-"):
            k, v = toks[idx].split("=", 1)
            if k:
                env_map[k] = v
            idx += 1
        toks = toks[idx:]
        if not toks:
            break
        head = Path(toks[0]).name.lower()
        if head not in _WRAPPER_CMDS:
            break
        rest = toks[1:]
        if head == "env":
            i = 0
            while i < len(rest):
                t = rest[i]
                if t == "--":
                    i += 1
                    break
                if t in {"-u", "-C", "-S"}:
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                if "=" in t:
                    k, v = t.split("=", 1)
                    if k:
                        env_map[k] = v
                    i += 1
                    continue
                break
            toks = rest[i:]
        elif head == "sudo":
            i = 0
            while i < len(rest):
                t = rest[i]
                if t == "--":
                    i += 1
                    break
                if t in {"-u", "-g", "-C", "-p", "-h", "-r", "-t"}:
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                if "=" in t:
                    k, v = t.split("=", 1)
                    if k:
                        env_map[k] = v
                    i += 1
                    continue
                break
            toks = rest[i:]
        elif head == "timeout":
            i = 0
            while i < len(rest) and rest[i].startswith("-"):
                if rest[i] in {"-s", "-k"}:
                    i += 2
                else:
                    i += 1
            if i < len(rest):
                i += 1
            toks = rest[i:]
        elif head == "nice":
            i = 0
            while i < len(rest) and rest[i].startswith("-"):
                if rest[i] == "-n":
                    i += 2
                else:
                    i += 1
            toks = rest[i:]
        elif head == "exec":
            i = 0
            while i < len(rest) and rest[i].startswith("-"):
                if rest[i] == "-a":
                    i += 2
                else:
                    i += 1
            toks = rest[i:]
        else:
            i = 0
            while i < len(rest) and rest[i].startswith("-"):
                if rest[i] == "--":
                    i += 1
                    break
                i += 1
            toks = rest[i:]
    return env_map


def _tokenize_command_with_parens_and_substs(command: str) -> list[tuple[str, list[str], list[str]]]:
    """按 shell 操作符切分命令，保留 '(' / ')' 边界、每段真实激活的命令替换载荷并过滤未加引号重定向。"""
    raw = str(command or "").strip()
    if not raw:
        return []
    lexed = _lex_shell_tokens(raw)

    items: list[tuple[str, list[str], list[str]]] = []
    cur: list[str] = []
    seg_substs: list[str] = []
    prev_op = ""
    saw_redir = False
    skip_next_redir_target = False
    for tok, is_op, substs, is_redir, needs_target in lexed:
        if is_op and tok == "(":
            skip_next_redir_target = False
            if cur or seg_substs:
                items.append((prev_op, cur, seg_substs))
                cur = []
                seg_substs = []
                prev_op = ""
            elif saw_redir and prev_op:
                items.append((prev_op, [], []))
                prev_op = ""
            saw_redir = False
            items.append(("(", [prev_op] if prev_op else [], []))
            prev_op = ""
            continue
        if is_op and tok == ")":
            skip_next_redir_target = False
            if cur or seg_substs:
                items.append((prev_op, cur, seg_substs))
                cur = []
                seg_substs = []
            elif saw_redir and prev_op:
                items.append((prev_op, [], []))
            elif prev_op == "&":
                items.append(("&", [], []))
            saw_redir = False
            prev_op = ""
            items.append((")", [], []))
            continue
        if is_op:
            skip_next_redir_target = False
            if cur or seg_substs:
                items.append((prev_op, cur, seg_substs))
                cur = []
                seg_substs = []
                saw_redir = False
                prev_op = tok
            elif saw_redir and prev_op:
                items.append((prev_op, [], []))
                saw_redir = False
                prev_op = tok
            elif tok == "\n" and prev_op in {"&&", "||", "|", "&", ";"}:
                pass
            else:
                saw_redir = False
                prev_op = tok
        else:
            for s in substs:
                if s not in seg_substs:
                    seg_substs.append(s)
            if is_redir:
                saw_redir = True
                skip_next_redir_target = needs_target
                continue
            if skip_next_redir_target:
                skip_next_redir_target = False
                continue
            cur.append(tok)
    if cur or seg_substs:
        items.append((prev_op, cur, seg_substs))
    elif saw_redir and prev_op:
        items.append((prev_op, [], []))
    elif prev_op == "&":
        items.append(("&", [], []))
    return items


def _tokenize_command_with_parens(command: str) -> list[tuple[str, list[str]]]:
    """按 shell 操作符切分命令，同时保留 '(' / ')' 子 shell 边界标记以便准确追踪 cd 作用域。"""
    return [(op, toks) for op, toks, _substs in _tokenize_command_with_parens_and_substs(command)]


def _git_dir_to_project_dir(git_dir: Path) -> Path:
    """将 --git-dir / GIT_DIR 指向的 .git 目录（或其 worktrees 子目录）还原为所属项目根目录。"""
    if git_dir.name == ".git":
        return git_dir.parent
    parts = git_dir.parts
    if ".git" in parts:
        idx = parts.index(".git")
        if idx > 0:
            return Path(*parts[:idx])
    return git_dir


def _extract_command_scope_targets_rec(
    command: str,
    cur_cwd: Path,
    commit_dirs: list[Path],
    test_dirs: list[Path],
    focus_dirs: list[Path],
    _depth: int = 0,
    allow_initial_certain: bool = True,
) -> None:
    if _depth > 3:
        return
    raw = str(command or "").strip()
    if not raw:
        return

    def _resolve_dir(raw_dir: str, base: Path, *, require_exists: bool = False) -> Path | None:
        cleaned = str(raw_dir or "").strip()
        if not cleaned or cleaned in {"-", "--"}:
            return None
        try:
            p = Path(cleaned).expanduser()
            if not p.is_absolute():
                p = base / p
            resolved = p.resolve()
            if require_exists and not resolved.is_dir():
                return None
            return resolved
        except OSError:
            return None

    items = _tokenize_command_with_parens_and_substs(raw)
    primary_cwd = cur_cwd
    certain_cwd: Path | None = cur_cwd if allow_initial_certain else None
    subshell_uncertain = not allow_initial_certain
    commit_cwds: list[Path] = [cur_cwd]
    history_cwds: list[Path] = [cur_cwd]
    if_depth = 0
    case_depth = 0
    loop_depth = 0
    brace_stack: list[bool] = []
    pending_func_body = False
    skip_func_parens = 0
    cwd_stack: list[tuple[Path, Path | None, list[Path], list[Path], bool, int, int, int, list[bool], bool]] = []

    def _brace_group_followed_by_subshell_op(open_idx: int, open_k_idx: int) -> bool:
        """检查从 open_idx[open_k_idx] 开启的花括号组 `{ ...; }` 在闭合 `}` 后是否紧跟 `|` / `&` / `||`。"""
        def _count_leading_braces(tok_list: list[str], start_k: int) -> int:
            cnt = 0
            kk = start_k
            while kk < len(tok_list):
                tk = tok_list[kk]
                if tk == "{":
                    cnt += 1
                    kk += 1
                elif tk == "function":
                    kk += 1
                    if kk < len(tok_list) and tok_list[kk] not in _SHELL_CONTROL_PREFIXES:
                        kk += 1
                elif tk in _SHELL_CONTROL_PREFIXES:
                    kk += 1
                else:
                    break
            return cnt

        b_depth = 1 + _count_leading_braces(items[open_idx][1], open_k_idx + 1)
        for j in range(open_idx + 1, len(items)):
            jop, jtoks, _jsub = items[j]
            if jop in {"(", ")"}:
                continue
            if not jtoks:
                continue
            if jtoks[0] == "}":
                b_depth -= 1
                if b_depth == 0:
                    if j + 1 < len(items):
                        nxt_op, nxt_toks, _ = items[j + 1]
                        eff = (
                            (nxt_toks[0] if nxt_toks else "")
                            if nxt_op == "("
                            else ("" if nxt_op == ")" else nxt_op)
                        )
                        return eff in {"|", "&", "||"}
                    return False
                continue
            b_depth += _count_leading_braces(jtoks, 0)
        return False

    for idx, (op, tokens, seg_substs) in enumerate(items):
        if skip_func_parens > 0:
            skip_func_parens -= 1
            continue
        if op == "(":
            paren_op = tokens[0] if tokens else ""
            cwd_stack.append(
                (
                    primary_cwd,
                    certain_cwd,
                    list(commit_cwds),
                    list(history_cwds),
                    subshell_uncertain,
                    if_depth,
                    case_depth,
                    loop_depth,
                    list(brace_stack),
                    pending_func_body,
                )
            )
            pending_func_body = False
            if paren_op in {"||", "|", "&"}:
                subshell_uncertain = True
                certain_cwd = None
            elif paren_op in {";", "\n"} and len(_dedup_paths(commit_cwds)) > 1:
                certain_cwd = None
            continue
        if op == ")":
            if cwd_stack:
                if case_depth > cwd_stack[-1][6]:
                    # case 分支模式结尾 ')'，并非闭合外层子 shell
                    continue
                (
                    primary_cwd,
                    certain_cwd,
                    commit_cwds,
                    history_cwds,
                    subshell_uncertain,
                    if_depth,
                    case_depth,
                    loop_depth,
                    brace_stack,
                    pending_func_body,
                ) = cwd_stack.pop()
            continue

        # 更新复合控制流（if/case/for/while/until/函数体/条件或管道花括号组）深度
        opened_compound = False
        is_posix_func_header = False
        if tokens:
            t0 = tokens[0]
            if t0 == "fi":
                if_depth = max(0, if_depth - 1)
            elif t0 == "esac" or (case_depth > 0 and t0 == "in" and len(tokens) >= 2 and tokens[1] == "esac"):
                case_depth = max(0, case_depth - 1)
            elif t0 == "done":
                loop_depth = max(0, loop_depth - 1)
            elif t0 == "}":
                if brace_stack:
                    brace_stack.pop()
            else:
                k_idx = 0
                while k_idx < len(tokens):
                    tk = tokens[k_idx]
                    if tk == "function":
                        pending_func_body = True
                        opened_compound = True
                        k_idx += 1
                        if k_idx < len(tokens) and tokens[k_idx] not in _SHELL_CONTROL_PREFIXES:
                            k_idx += 1
                        if k_idx >= len(tokens):
                            if (
                                idx + 2 < len(items)
                                and items[idx + 1][0] == "("
                                and items[idx + 2][0] == ")"
                                and not (items[idx + 1][1] and items[idx + 1][1][0])
                            ):
                                skip_func_parens = 2
                            break
                        continue
                    if tk == "if":
                        if_depth += 1
                        opened_compound = True
                        pending_func_body = False
                    elif tk == "case":
                        if not (k_idx + 3 < len(tokens) and tokens[k_idx + 2] == "in" and tokens[k_idx + 3] == "esac"):
                            case_depth += 1
                        opened_compound = True
                        pending_func_body = False
                    elif tk in {"for", "while", "until", "select"}:
                        loop_depth += 1
                        opened_compound = True
                        pending_func_body = False
                    elif tk == "{":
                        is_cond_brace = (
                            pending_func_body
                            or (op in {"&&", "||", "|"})
                            or (if_depth > 0)
                            or (case_depth > 0)
                            or (loop_depth > 0)
                            or any(brace_stack)
                            or _brace_group_followed_by_subshell_op(idx, k_idx)
                        )
                        brace_stack.append(is_cond_brace)
                        opened_compound = True
                        pending_func_body = False
                    elif tk in _SHELL_CONTROL_PREFIXES:
                        pass
                    else:
                        # 识别前缀之后或独立的 POSIX 函数定义 `name() ...`
                        if (
                            k_idx == len(tokens) - 1
                            and tk not in {"fi", "esac", "done", "}", "case", "for", "select", "function"}
                            and idx + 2 < len(items)
                            and items[idx + 1][0] == "("
                            and items[idx + 2][0] == ")"
                            and not (items[idx + 1][1] and items[idx + 1][1][0])
                        ):
                            pending_func_body = True
                            opened_compound = True
                            skip_func_parens = 2
                            is_posix_func_header = True
                        break
                    k_idx += 1
        if is_posix_func_header:
            continue

        in_control_flow = (
            (if_depth > 0)
            or (case_depth > 0)
            or (loop_depth > 0)
            or any(brace_stack)
            or pending_func_body
        )

        # 若此前存在条件 cd（commit_cwds 多于一个候选目录），遇到非 && 分隔符时当前实际目录不再确定
        if op in {";", "\n", "||", "&"} and len(_dedup_paths(commit_cwds)) > 1:
            certain_cwd = None

        # 按当前段所处的目录即时扫描本段内真实激活的命令替换 $(...) / `...`，避免被后续 cd 改写 cwd
        for sub in seg_substs:
            for base_d in _dedup_paths(commit_cwds):
                sub_certain = (
                    (not subshell_uncertain)
                    and (not in_control_flow)
                    and certain_cwd is not None
                    and _canon_path(base_d) == _canon_path(certain_cwd)
                )
                _extract_command_scope_targets_rec(
                    sub,
                    base_d,
                    commit_dirs,
                    test_dirs,
                    focus_dirs,
                    _depth + 1,
                    allow_initial_certain=sub_certain,
                )

        lead_env = _extract_leading_env_vars(tokens)
        stripped_tokens, _ = _strip_shell_prefixes(tokens)
        unwrapped = _unwrap_command_tokens(stripped_tokens)
        if not unwrapped:
            if pending_func_body and not opened_compound:
                pending_func_body = False
            continue
        head = Path(unwrapped[0]).name.lower()
        rest = unwrapped[1:]

        if head == "cd":
            target_arg = ""
            i = 0
            while i < len(rest):
                tok = rest[i]
                if tok == "--":
                    if i + 1 < len(rest):
                        target_arg = rest[i + 1]
                    break
                if tok.startswith("-") and tok != "-":
                    i += 1
                    continue
                target_arg = tok
                break
            if not target_arg:
                # 裸 cd（或 cd --）会切换到 $HOME
                target_arg = "~"
            next_op = ""
            if idx + 1 < len(items):
                nxt_op, nxt_tokens, _nxt_substs = items[idx + 1]
                if nxt_op == "(":
                    next_op = nxt_tokens[0] if nxt_tokens else ""
                elif nxt_op == ")":
                    next_op = ""
                else:
                    next_op = nxt_op
            # 仅当 cd 自身被管道或后台操作符直接放进子 shell（next_op in {'|', '&'}）时，不改写外层 cwd；
            # 注意 op == '&' 是前一条后台命令结束后的前台命令，必须正常更新 cwd。
            if next_op not in {"|", "&"}:
                if target_arg == "-":
                    # cd - 切回 $OLDPWD，静态无法确定精确目录，清空 certain_cwd 并保守并入全部历史可达目录
                    certain_cwd = None
                    old_candidates = _dedup_paths([*commit_cwds, *history_cwds, cur_cwd])
                    history_cwds = list(old_candidates)
                    commit_cwds = old_candidates
                    if pending_func_body and not opened_compound:
                        pending_func_body = False
                    continue

                resolved_primary = _resolve_dir(target_arg, primary_cwd, require_exists=True)
                if resolved_primary is not None:
                    primary_cwd = resolved_primary
                    focus_dirs.append(resolved_primary)
                resolved_candidates: list[Path] = []
                all_resolved = True
                for base_d in commit_cwds:
                    r_dir = _resolve_dir(target_arg, base_d, require_exists=True)
                    if r_dir is not None:
                        resolved_candidates.append(r_dir)
                    else:
                        # 若某候选目录下子目录不存在，shell 会留在原 base_d，必须保留防止绕过提交门禁
                        all_resolved = False
                        resolved_candidates.append(base_d)
                resolved_candidates = _dedup_paths(resolved_candidates)
                history_cwds = _dedup_paths([*history_cwds, *commit_cwds])
                if in_control_flow or op in {"&&", "||", "|"} or next_op == "||":
                    # 条件控制流/函数定义/管道/|| 兜底下的 cd 可能未执行，commit_cwds 保留保守并集防止绕过提交门禁
                    commit_cwds = _dedup_paths([*commit_cwds, *resolved_candidates])
                else:
                    commit_cwds = resolved_candidates

                if subshell_uncertain or in_control_flow:
                    certain_cwd = None
                else:
                    resolved_certain: Path | None = None
                    if certain_cwd is not None:
                        resolved_certain = _resolve_dir(target_arg, certain_cwd, require_exists=True)
                    elif all_resolved and len(resolved_candidates) == 1:
                        resolved_certain = resolved_candidates[0]

                    if op in {"", ";", "\n", "&"} and next_op not in {"|", "&", "||"}:
                        certain_cwd = resolved_certain
                    elif op == "&&" and next_op == "&&" and certain_cwd is not None:
                        certain_cwd = resolved_certain
                    else:
                        certain_cwd = None
            if pending_func_body and not opened_compound:
                pending_func_body = False
            continue

        if head == "git":
            is_commit_seg = _tokens_contain_git_commit(tokens)
            base_list = _dedup_paths(commit_cwds) if is_commit_seg else [primary_cwd]
            for base_d in base_list:
                git_cwd = base_d
                work_tree_dir: Path | None = None
                git_dir_path: Path | None = None
                i = 0
                while i < len(rest):
                    tok = rest[i]
                    if tok == "-C" and i + 1 < len(rest):
                        resolved = _resolve_dir(rest[i + 1], git_cwd)
                        if resolved is not None:
                            git_cwd = resolved
                        i += 2
                        continue
                    if tok.startswith("-C") and len(tok) > 2:
                        resolved = _resolve_dir(tok[2:], git_cwd)
                        if resolved is not None:
                            git_cwd = resolved
                        i += 1
                        continue
                    if tok == "--work-tree" and i + 1 < len(rest):
                        resolved = _resolve_dir(rest[i + 1], git_cwd)
                        if resolved is not None:
                            work_tree_dir = resolved
                        i += 2
                        continue
                    if tok.startswith("--work-tree="):
                        resolved = _resolve_dir(tok.split("=", 1)[1], git_cwd)
                        if resolved is not None:
                            work_tree_dir = resolved
                        i += 1
                        continue
                    if tok == "--git-dir" and i + 1 < len(rest):
                        resolved = _resolve_dir(rest[i + 1], git_cwd)
                        if resolved is not None:
                            git_dir_path = _git_dir_to_project_dir(resolved)
                        i += 2
                        continue
                    if tok.startswith("--git-dir="):
                        resolved = _resolve_dir(tok.split("=", 1)[1], git_cwd)
                        if resolved is not None:
                            git_dir_path = _git_dir_to_project_dir(resolved)
                        i += 1
                        continue
                    if tok in _GIT_GLOBAL_VALUE_FLAGS:
                        i += 2
                        continue
                    if tok.startswith("-"):
                        i += 1
                        continue
                    break

                if work_tree_dir is None and lead_env.get("GIT_WORK_TREE"):
                    resolved = _resolve_dir(lead_env["GIT_WORK_TREE"], git_cwd)
                    if resolved is not None:
                        work_tree_dir = resolved
                if git_dir_path is None and lead_env.get("GIT_DIR"):
                    resolved = _resolve_dir(lead_env["GIT_DIR"], git_cwd)
                    if resolved is not None:
                        git_dir_path = _git_dir_to_project_dir(resolved)

                git_targets: list[Path] = []
                if work_tree_dir is not None:
                    git_targets.append(work_tree_dir)
                if git_dir_path is not None and git_dir_path not in git_targets:
                    git_targets.append(git_dir_path)
                if not git_targets:
                    git_targets.append(git_cwd)

                focus_dirs.extend(git_targets)
                if is_commit_seg:
                    commit_dirs.extend(git_targets)
            if pending_func_body and not opened_compound:
                pending_func_body = False
            continue

        inner = _extract_shell_c_payload(unwrapped)
        if inner:
            for base_d in _dedup_paths(commit_cwds):
                inner_certain = (
                    (not in_control_flow)
                    and certain_cwd is not None
                    and _canon_path(base_d) == _canon_path(certain_cwd)
                )
                _extract_command_scope_targets_rec(
                    inner,
                    base_d,
                    commit_dirs,
                    test_dirs,
                    focus_dirs,
                    _depth + 1,
                    allow_initial_certain=inner_certain,
                )
            if pending_func_body and not opened_compound:
                pending_func_body = False
            continue

        focus_dirs.append(primary_cwd)
        if _segment_is_test_runner(tokens) and (not in_control_flow) and certain_cwd is not None:
            test_dirs.append(certain_cwd)
        if pending_func_body and not opened_compound:
            pending_func_body = False


def _dedup_paths(paths: list[Path]) -> list[Path]:
    dedup: list[Path] = []
    seen: set[str] = set()
    for p in paths:
        key = _canon_path(p)
        if key not in seen:
            seen.add(key)
            dedup.append(p)
    return dedup


def extract_command_scope_targets(command: str, base_cwd: str | Path) -> dict[str, list[Path]]:
    """按命令分段归属提取作用域目录：
    - commit_dirs: 实际执行 git commit 的目标目录列表
    - test_dirs: 实际执行测试命令的目标目录列表
    - focus_dirs: 整条命令涉及的目录列表（无显式切换时回退为 [base_cwd]）
    """
    base = Path(base_cwd)
    try:
        resolved_base = base.resolve()
    except OSError:
        resolved_base = base
    commit_dirs: list[Path] = []
    test_dirs: list[Path] = []
    focus_dirs: list[Path] = []
    _extract_command_scope_targets_rec(command, resolved_base, commit_dirs, test_dirs, focus_dirs)
    dedup_focus = _dedup_paths(focus_dirs) or [resolved_base]
    dedup_commit = _dedup_paths(commit_dirs)
    if not dedup_commit and _is_git_commit_command(command):
        dedup_commit = list(dedup_focus)
    return {
        "commit_dirs": dedup_commit,
        "test_dirs": _dedup_paths(test_dirs),
        "focus_dirs": dedup_focus,
    }


def _is_git_commit_command(command: str, _depth: int = 0) -> bool:
    """精确检测命令中是否包含实际的 git commit（穿透包装器、子 shell、$() 与 sh -c，排除 --dry-run / --help）。"""
    if _depth > 3:
        return False
    raw = str(command or "").strip()
    if not raw:
        return False

    for op, tokens, seg_substs in _tokenize_command_with_parens_and_substs(raw):
        if op not in {"(", ")"}:
            if _tokens_contain_git_commit(tokens):
                return True
            stripped, _ = _strip_shell_prefixes(tokens)
            unwrapped = _unwrap_command_tokens(stripped)
            inner = _extract_shell_c_payload(unwrapped)
            if inner and _is_git_commit_command(inner, _depth + 1):
                return True
        for sub in seg_substs:
            if _is_git_commit_command(sub, _depth + 1):
                return True
    return False


def _segment_is_test_runner(tokens: list[str]) -> bool:
    stripped, _ = _strip_shell_prefixes(tokens)
    unwrapped = _unwrap_command_tokens(stripped)
    if not unwrapped:
        return False
    # 若带 --help / -h / --version / -V 则不是实际执行测试
    for arg in unwrapped[1:]:
        if arg == "--":
            break
        if arg in {"--help", "-h", "--version", "-V"}:
            return False

    head = Path(unwrapped[0]).name.lower()
    args = unwrapped[1:]

    if head in _DIRECT_TEST_BINS:
        return True
    if _PYTHON_BIN_RE.match(head):
        for i, a in enumerate(args):
            if a == "-m" and i + 1 < len(args) and args[i + 1] in {"pytest", "unittest"}:
                return True
        return False
    if head == "swift":
        return bool(args) and args[0] == "test"
    if head == "xcodebuild":
        return any(a in {"test", "test-without-building"} for a in args)
    if head in {"npm", "pnpm", "yarn", "bun"}:
        if args and args[0] == "test":
            return True
        if len(args) >= 2 and args[0] == "run" and args[1] == "test":
            return True
        return False
    if head in {"go", "cargo"}:
        return bool(args) and args[0] == "test"
    if head == "node":
        return "--test" in args
    return False


def _analyze_test_command(command: str) -> tuple[bool, bool]:
    """返回 (is_test_cmd, can_mark_passed)。

    can_mark_passed 为 False 的典型情况：`pytest || true`、`pytest; true`、`pytest | cat`、
    `pytest && true || true`、`true || (cd a && pytest)`、`(pytest && true) && echo ok || true`，
    这些写法可能掩盖测试真实非零退出码或短路跳过测试，因此退出码 0 时不允许标记 tests_status='passed'。
    """
    items = _tokenize_command_with_parens(command)
    if not items:
        return False, False

    def _has_masking_sibling_after(start_idx: int) -> bool:
        """在同一括号层级向后扫描所有剩余兄弟节点，检测可掩盖失败退出码的操作符（忽略 case 分支 ')'）。"""
        rel_depth = 0
        rel_case_depth = 0
        rel_paren_case_depths: list[int] = []
        immediate = True
        for j in range(start_idx + 1, len(items)):
            jop, jtoks = items[j]
            if jop == "(":
                if rel_depth == 0:
                    eff_op = jtoks[0] if jtoks else ""
                    if eff_op in {"||", ";", "\n", "&"} or (immediate and eff_op == "|"):
                        return True
                    immediate = False
                rel_paren_case_depths.append(rel_case_depth)
                rel_depth += 1
                continue
            if jop == ")":
                if rel_depth == 0:
                    if rel_case_depth > 0:
                        # 当前层级内 case 模式结尾 ')'，并非闭合外层子 shell
                        continue
                    break
                if rel_paren_case_depths and rel_case_depth > rel_paren_case_depths[-1]:
                    continue
                if rel_paren_case_depths:
                    rel_paren_case_depths.pop()
                rel_depth -= 1
                continue
            if jtoks:
                if jtoks[0] == "esac" or (
                    rel_case_depth > 0 and jtoks[0] == "in" and len(jtoks) >= 2 and jtoks[1] == "esac"
                ):
                    rel_case_depth = max(0, rel_case_depth - 1)
                else:
                    jk = 0
                    while jk < len(jtoks):
                        tk = jtoks[jk]
                        if tk == "function":
                            jk += 1
                            if jk < len(jtoks) and jtoks[jk] not in _SHELL_CONTROL_PREFIXES:
                                jk += 1
                            continue
                        if tk == "case":
                            if not (jk + 3 < len(jtoks) and jtoks[jk + 2] == "in" and jtoks[jk + 3] == "esac"):
                                rel_case_depth += 1
                            jk += 1
                            continue
                        if tk in _SHELL_CONTROL_PREFIXES:
                            jk += 1
                            continue
                        break
            if rel_depth == 0:
                if jop in {"||", ";", "\n", "&"} or (immediate and jop == "|"):
                    return True
                # ')' 后紧跟仅含重定向命令替换的空词段（jop == "" 且 jtoks == []）时，不破坏紧邻管道检测
                if jop or jtoks:
                    immediate = False
        return False

    # 预计算每对括号的 (open_op, close_idx, is_negated, is_func_body)，并追踪 case_depth 防止 case 模式 ')' 提前弹栈
    open_stack: list[tuple[int, str, bool, bool, int]] = []
    paren_meta: dict[int, tuple[str, int, bool, bool]] = {}
    pre_case_depth = 0
    pre_pending_func = False
    pre_skip_func_parens = 0
    for idx, (op, tokens) in enumerate(items):
        if pre_skip_func_parens > 0:
            pre_skip_func_parens -= 1
            continue
        if op == "(":
            open_op = tokens[0] if tokens else ""
            is_negated = False
            if idx > 0:
                prev_op_item, prev_toks = items[idx - 1]
                if prev_op_item not in {"(", ")"} and prev_toks and prev_toks[-1] == "!":
                    is_negated = True
            open_stack.append((idx, open_op, is_negated, pre_pending_func, pre_case_depth))
            pre_pending_func = False
            continue
        if op == ")":
            if open_stack:
                if pre_case_depth > open_stack[-1][4]:
                    continue
                open_idx, open_op, is_negated, is_func_body, _saved_cd = open_stack.pop()
                paren_meta[open_idx] = (open_op, idx, is_negated, is_func_body)
            continue
        if tokens:
            if tokens[0] == "esac" or (
                pre_case_depth > 0 and tokens[0] == "in" and len(tokens) >= 2 and tokens[1] == "esac"
            ):
                pre_case_depth = max(0, pre_case_depth - 1)
                pre_pending_func = False
            else:
                pk = 0
                saw_trailing_func = False
                while pk < len(tokens):
                    tk = tokens[pk]
                    if tk == "function":
                        pk += 1
                        if pk < len(tokens) and tokens[pk] not in _SHELL_CONTROL_PREFIXES:
                            pk += 1
                        if pk >= len(tokens):
                            saw_trailing_func = True
                            if (
                                idx + 2 < len(items)
                                and items[idx + 1][0] == "("
                                and items[idx + 2][0] == ")"
                                and not (items[idx + 1][1] and items[idx + 1][1][0])
                            ):
                                pre_skip_func_parens = 2
                            break
                        continue
                    if tk == "case":
                        if not (pk + 3 < len(tokens) and tokens[pk + 2] == "in" and tokens[pk + 3] == "esac"):
                            pre_case_depth += 1
                        pk += 1
                        continue
                    if tk in _SHELL_CONTROL_PREFIXES:
                        pk += 1
                        continue
                    if (
                        pk == len(tokens) - 1
                        and tk not in {"fi", "esac", "done", "}", "case", "for", "select", "function"}
                        and idx + 2 < len(items)
                        and items[idx + 1][0] == "("
                        and items[idx + 2][0] == ")"
                        and not (items[idx + 1][1] and items[idx + 1][1][0])
                    ):
                        saw_trailing_func = True
                        pre_skip_func_parens = 2
                    break
                pre_pending_func = saw_trailing_func

    found_test = False
    can_mark = True
    active_parens: list[tuple[str, int, bool, bool, int]] = []
    cur_case_depth = 0
    cur_if_depth = 0
    cur_loop_depth = 0
    cur_func_brace_depth = 0
    cur_pending_func = False
    cur_skip_func_parens = 0
    for idx, (op, tokens) in enumerate(items):
        if cur_skip_func_parens > 0:
            cur_skip_func_parens -= 1
            continue
        if op == "(":
            p_open_op, p_close_idx, p_neg, p_func = paren_meta.get(
                idx, (tokens[0] if tokens else "", -1, False, cur_pending_func)
            )
            active_parens.append((p_open_op, p_close_idx, p_neg, p_func or cur_pending_func, cur_case_depth))
            cur_pending_func = False
            continue
        if op == ")":
            if active_parens:
                if cur_case_depth > active_parens[-1][4]:
                    continue
                active_parens.pop()
            continue

        opened_compound = False
        is_posix_func_header = False
        if tokens:
            t0 = tokens[0]
            if t0 == "fi":
                cur_if_depth = max(0, cur_if_depth - 1)
            elif t0 == "esac" or (cur_case_depth > 0 and t0 == "in" and len(tokens) >= 2 and tokens[1] == "esac"):
                cur_case_depth = max(0, cur_case_depth - 1)
            elif t0 == "done":
                cur_loop_depth = max(0, cur_loop_depth - 1)
            elif t0 == "}":
                cur_func_brace_depth = max(0, cur_func_brace_depth - 1)
            else:
                ck = 0
                while ck < len(tokens):
                    tk = tokens[ck]
                    if tk == "function":
                        cur_pending_func = True
                        opened_compound = True
                        ck += 1
                        if ck < len(tokens) and tokens[ck] not in _SHELL_CONTROL_PREFIXES:
                            ck += 1
                        if ck >= len(tokens):
                            if (
                                idx + 2 < len(items)
                                and items[idx + 1][0] == "("
                                and items[idx + 2][0] == ")"
                                and not (items[idx + 1][1] and items[idx + 1][1][0])
                            ):
                                cur_skip_func_parens = 2
                            break
                        continue
                    if tk == "if":
                        cur_if_depth += 1
                        opened_compound = True
                        cur_pending_func = False
                    elif tk == "case":
                        if not (ck + 3 < len(tokens) and tokens[ck + 2] == "in" and tokens[ck + 3] == "esac"):
                            cur_case_depth += 1
                        opened_compound = True
                        cur_pending_func = False
                    elif tk in {"for", "while", "until", "select"}:
                        cur_loop_depth += 1
                        opened_compound = True
                        cur_pending_func = False
                    elif tk == "{":
                        if cur_pending_func or cur_func_brace_depth > 0:
                            cur_func_brace_depth += 1
                        opened_compound = True
                        cur_pending_func = False
                    elif tk in _SHELL_CONTROL_PREFIXES:
                        pass
                    else:
                        if (
                            ck == len(tokens) - 1
                            and tk not in {"fi", "esac", "done", "}", "case", "for", "select", "function"}
                            and idx + 2 < len(items)
                            and items[idx + 1][0] == "("
                            and items[idx + 2][0] == ")"
                            and not (items[idx + 1][1] and items[idx + 1][1][0])
                        ):
                            cur_pending_func = True
                            opened_compound = True
                            cur_skip_func_parens = 2
                            is_posix_func_header = True
                        break
                    ck += 1
        if is_posix_func_header:
            continue

        in_non_exec_or_cond = (
            (cur_if_depth > 0)
            or (cur_case_depth > 0)
            or (cur_loop_depth > 0)
            or (cur_func_brace_depth > 0)
            or cur_pending_func
        )
        if _segment_is_test_runner(tokens):
            found_test = True
            _, seg_neg_or_cond = _strip_shell_prefixes(tokens)
            if in_non_exec_or_cond or seg_neg_or_cond or op in {"||", "|", "&"}:
                can_mark = False
            elif _has_masking_sibling_after(idx):
                can_mark = False
            else:
                for p_open_op, p_close_idx, p_negated, p_func_body, _p_cd in active_parens:
                    if p_negated or p_func_body or p_open_op in {"||", "|", "&"}:
                        can_mark = False
                        break
                    if p_close_idx >= 0 and _has_masking_sibling_after(p_close_idx):
                        can_mark = False
                        break
        if cur_pending_func and not opened_compound:
            cur_pending_func = False

    if not found_test:
        return False, False
    return True, can_mark


def _is_test_command(command: str) -> bool:
    is_test, _ = _analyze_test_command(command)
    return is_test

