#!/usr/bin/env python3
"""ボットとワーカーの環境で、禁止の宛先へのマージと push を実行前に止める。

decide() がネットワークも git も使わない判定の本体。作業ディレクトリの remote は
呼び出し側が読み、RepoInfo の値として渡す。hook_main() は Claude Code と Codex の
PreToolUse から呼ばれる入口で、Orca が起動したセッション（ORCA_AGENT_SESSION_ID）の
ときだけ判定する。
"""

from __future__ import annotations

import contextlib
import fnmatch
import itertools
import json
import os
import posixpath
import re
import shlex
import stat
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from urllib.parse import unquote

DEFAULT_BLOCKED = ("nrslib",)
EXTRA_BLOCKED_ENV = "UPSTREAM_GUARD_EXTRA_BLOCKED"
EXTRA_BLOCKED_FILE = "~/.config/upstream-guard/extra-blocked"
ADVICE = "上流の PR のマージ・ドラフト解除・クローズ・非ドラフト作成と push は、上流のメンテナまたはオーナーが行います。必要なら副元帥へ。"


# ---------------------------------------------------------------------------
# 値の型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Remote:
    fetch_urls: tuple[str, ...] = ()
    push_urls: tuple[str, ...] = ()
    gh_resolved: str | None = None  # remote.<name>.gh-resolved（gh repo set-default）
    readable: bool = True  # URL を読めなかった（タイムアウトなど）ときは False


@dataclass(frozen=True)
class RepoInfo:
    remotes: Mapping[str, Remote] = field(default_factory=dict)
    # git push を引数なしで打ったときの宛先（remote 名か URL）。決まらなければ None
    default_push_remote: str | None = None
    git_aliases: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    reason: str = ""
    # 通すが、宛先を判定できなかったことを知らせる 1 行（allow と warn を分ける）
    warning: str = ""
    # 拒否のうち、宛先を決められなかったもの（「何の、なぜ」）。禁止の宛先の語が見当たらなければ warn にする
    unresolved: str = ""
    # 入力に cwd が無く、推定した場所（Cursor の作業ツリー）で決まった判定（decide_located の手順 4 と 6）
    estimated: bool = False

    @property
    def kind(self) -> str:
        if not self.allowed:
            return "deny"
        return "warn" if self.warning else "allow"


ALLOW = Verdict(True)

# 場所の鍵。作業ディレクトリはそのままの絶対パス、--git-dir は接頭辞つき
GIT_DIR_PREFIX = "--git-dir="


class ParseError(Exception):
    """コマンドの文字列を解析できない。"""


# ---------------------------------------------------------------------------
# 宛先
# ---------------------------------------------------------------------------

_SCP_LIKE = re.compile(r"^(?:[^@/\s]+@)?[^/:\s]+:(?!//)(.+)$")
_URL = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://(?:[^@/]*@)?[^/]+/(.+)$")


def repo_from_url(url: str) -> str | None:
    """URL・ssh の形・owner/repo から "owner/repo"（小文字）を取り出す。"""
    url = unquote(url.strip())
    m = _URL.match(url)
    path = m.group(1) if m else None
    if path is None:
        m = _SCP_LIKE.match(url)
        path = m.group(1) if m else None
    if path is None:
        return None
    parts = [p for p in posixpath.normpath("/" + path).split("/") if p]
    if len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1]
    repo = repo.removesuffix(".git")
    if not owner or not repo:
        return None
    return f"{owner}/{repo}".lower()


def repo_from_gh_arg(value: str) -> str | None:
    """gh の -R / GH_REPO の値（[HOST/]OWNER/REPO か URL）。"""
    if "://" in value or "@" in value:
        return repo_from_url(value)
    parts = [p for p in value.strip().split("/") if p]
    if len(parts) == 2:
        return f"{parts[0]}/{parts[1].removesuffix('.git')}".lower()
    if len(parts) == 3:
        return f"{parts[1]}/{parts[2].removesuffix('.git')}".lower()
    return None


def blocked_entry(repo: str, blocked: tuple[str, ...]) -> str | None:
    owner = repo.split("/")[0]
    for entry in blocked:
        e = entry.lower()
        if e == repo or e == owner:
            return entry
    return None


def normalize_blocked(entries) -> tuple[str, ...]:
    out: list[str] = []
    for raw in entries:
        e = raw.strip().strip("/").lower()
        if e and e not in out:
            out.append(e)
    return tuple(out)


def looks_like_url(value: str) -> bool:
    return (
        "://" in value
        or bool(_SCP_LIKE.match(value))
        and not value.startswith(("/", "."))
    )


def looks_like_path(value: str) -> bool:
    return value.startswith(("/", "./", "../", "~")) or value in (".", "..")


# ---------------------------------------------------------------------------
# シェルの字句解析
# ---------------------------------------------------------------------------


@dataclass
class Word:
    # 部品: ("lit", 文字列) / ("var", 名前) / ("sub", コマンド置換の中身)
    parts: list[tuple[str, str]]
    raw: str = ""


@dataclass
class Op:
    value: str


@dataclass
class Redirect:
    op: str
    target: Word | None
    heredoc: str | None = None
    expands: bool = (
        False  # 区切りに引用符がないヒアドキュメントは、本文の $(...) を実行する
    )


_OPERATORS = ("&&", "||", ";;", "|&", ";", "&", "|", "(", ")", "\n")
_ANSI_ESCAPES = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "E": "\x1b",
    "f": "\f",
    "v": "\v",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "?": "?",
}


def _read_balanced(s: str, i: int, open_ch: str, close_ch: str) -> int:
    """s[i] は open_ch の次。対応する close_ch の位置を返す（引用符を考慮）。"""
    depth = 1
    pending: list[tuple[str, bool]] = []
    while i < len(s):
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == "\n" and pending:
            i = _skip_heredoc_bodies(s, i + 1, pending)
            continue
        m = (
            re.match(r"<<(-?)[ \t]*(['\"]?)([A-Za-z0-9_.-]+)\2", s[i:])
            if c == "<"
            else None
        )
        if m and not s.startswith("<<<", i):
            pending.append((m.group(3), m.group(1) == "-"))
            i += len(m.group(0))
            continue
        if c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise ParseError("閉じていない引用符")
            i = j + 1
            continue
        if c == '"':
            i = _skip_double(s, i + 1)
            continue
        if c == "`":
            j = s.find("`", i + 1)
            if j < 0:
                raise ParseError("閉じていないバッククォート")
            i = j + 1
            continue
        if c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ParseError(f"閉じていない {open_ch}")


def _skip_heredoc_bodies(s: str, i: int, pending: list[tuple[str, bool]]) -> int:
    for delim, strip_tabs in pending:
        while i < len(s):
            j = s.find("\n", i)
            line = s[i:] if j < 0 else s[i:j]
            i = len(s) if j < 0 else j + 1
            if (line.lstrip("\t") if strip_tabs else line) == delim:
                break
    pending.clear()
    return i


def _skip_double(s: str, i: int) -> int:
    while i < len(s):
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == '"':
            return i + 1
        if c == "$" and s.startswith("$(", i):
            i = _read_balanced(s, i + 2, "(", ")") + 1
            continue
        if c == "`":
            j = s.find("`", i + 1)
            if j < 0:
                raise ParseError("閉じていないバッククォート")
            i = j + 1
            continue
        i += 1
    raise ParseError("閉じていない引用符")


def _read_dollar(s: str, i: int, parts: list[tuple[str, str]]) -> int:
    """s[i] は "$"。部品を足して、次の位置を返す。"""
    nxt = s[i + 1] if i + 1 < len(s) else ""
    if s.startswith("$((", i):
        end = _read_balanced(s, i + 3, "(", ")")
        parts.append(("var", "$((…))"))
        if "$(" in s[i + 3 : end] or "`" in s[i + 3 : end]:
            parts.append(("sub", s[i + 3 : end]))
        return end + 2 if s[end + 1 : end + 2] == ")" else end + 1
    if nxt == "(":
        end = _read_balanced(s, i + 2, "(", ")")
        parts.append(("sub", s[i + 2 : end]))
        return end + 1
    if nxt == "{":
        end = _read_balanced(s, i + 2, "{", "}")
        inner = s[i + 2 : end]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", inner):
            parts.append(("var", inner))
        else:
            parts.append(("var", "${" + inner + "}"))
            if "$(" in inner or "`" in inner:
                parts.append(("sub", inner))
        return end + 1
    if nxt == "'":
        return _read_ansi_c(s, i + 2, parts)
    if nxt == '"':
        return i + 1  # $"..." は "..." と同じに扱う
    m = re.match(r"[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-]", s[i + 1 :])
    if m:
        parts.append(("var", m.group(0)))
        return i + 1 + len(m.group(0))
    parts.append(("lit", "$"))
    return i + 1


def _read_ansi_c(s: str, i: int, parts: list[tuple[str, str]]) -> int:
    out = []
    while i < len(s):
        c = s[i]
        if c == "'":
            parts.append(("lit", "".join(out)))
            return i + 1
        if c == "\\" and i + 1 < len(s):
            e = s[i + 1]
            if e in _ANSI_ESCAPES:
                out.append(_ANSI_ESCAPES[e])
                i += 2
                continue
            m = re.match(
                r"x([0-9a-fA-F]{1,2})|u([0-9a-fA-F]{1,4})|U([0-9a-fA-F]{1,8})|([0-7]{1,3})",
                s[i + 1 :],
            )
            if m:
                h = next(g for g in m.groups() if g is not None)
                out.append(chr(int(h, 8 if m.group(4) else 16)))
                i += 1 + len(m.group(0))
                continue
            out.append(e)
            i += 2
            continue
        out.append(c)
        i += 1
    raise ParseError("閉じていない $'")


def tokenize(s: str) -> list:
    tokens: list = []
    pending_heredocs: list[tuple[Redirect, str, bool]] = []
    i = 0
    n = len(s)
    while i < n:
        c = s[i]
        if c in " \t":
            i += 1
            continue
        if c == "\\" and s.startswith("\\\n", i):
            i += 2
            continue
        if c == "#":
            j = s.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "\n":
            tokens.append(Op("\n"))
            i += 1
            if pending_heredocs:
                i = _read_heredocs(s, i, pending_heredocs)
            continue
        if s.startswith(("<(", ">("), i):  # プロセス置換も中身を実行する
            end = _read_balanced(s, i + 2, "(", ")")
            tokens.append(Word([("sub", s[i + 2 : end])], s[i : end + 1]))
            i = end + 1
            continue
        m = re.match(r"(\d*)(<<<|<<-|<<|>>|>&|<&|&>>|&>|>\||<>|>|<)", s[i:])
        if m:
            op = m.group(2)
            i += len(m.group(0))
            while i < n and s[i] in " \t":
                i += 1
            if op in ("<<", "<<-"):
                word, i = _read_word(s, i)
                delim = "".join(t for _, t in word.parts)
                red = Redirect(op, None)
                red.expands = not any(q in word.raw for q in "'\"\\")
                pending_heredocs.append((red, delim, op == "<<-"))
                tokens.append(red)
                continue
            if op in (">&", "<&") and re.match(r"\d|-", s[i : i + 1]):
                i += 1
                tokens.append(Redirect(op, None))
                continue
            word, i = _read_word(s, i)
            tokens.append(Redirect(op, word))
            continue
        op = next((o for o in _OPERATORS if s.startswith(o, i)), None)
        if op:
            tokens.append(Op(op))
            i += len(op)
            continue
        word, i = _read_word(s, i)
        tokens.append(word)
    if pending_heredocs:
        _read_heredocs(s, n, pending_heredocs)
    return tokens


def _read_heredocs(s: str, i: int, pending: list[tuple[Redirect, str, bool]]) -> int:
    for red, delim, strip_tabs in pending:
        body = []
        while i <= len(s):
            j = s.find("\n", i)
            line = s[i:] if j < 0 else s[i:j]
            i = len(s) + 1 if j < 0 else j + 1
            check = line.lstrip("\t") if strip_tabs else line
            if check == delim:
                break
            body.append(line)
        red.heredoc = "\n".join(body)
    pending.clear()
    return min(i, len(s))


_BRACE = re.compile(r"\{[^{}\s]*(?:,|\.\.)[^{}\s]*\}")


def _read_word(s: str, i: int) -> tuple[Word, int]:
    parts: list[tuple[str, str]] = []
    unquoted: list[str] = []
    start = i
    n = len(s)
    while i < n:
        c = s[i]
        if c in " \t\n;&|()<>":
            break
        if c == "\\":
            if i + 1 < n:
                if s[i + 1] != "\n":
                    parts.append(("lit", s[i + 1]))
                i += 2
            else:
                i += 1
            continue
        if c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise ParseError("閉じていない引用符")
            parts.append(("lit", s[i + 1 : j]))
            i = j + 1
            continue
        if c == '"':
            i = _read_double(s, i + 1, parts)
            continue
        if c == "$":
            i = _read_dollar(s, i, parts)
            continue
        if c == "`":
            j = s.find("`", i + 1)
            if j < 0:
                raise ParseError("閉じていないバッククォート")
            parts.append(("sub", s[i + 1 : j]))
            i = j + 1
            continue
        parts.append(("lit", c))
        unquoted.append(c)
        i += 1
    if not parts and i == start:
        raise ParseError(f"解析できない文字: {s[i : i + 1]!r}")
    if _BRACE.search("".join(unquoted)):
        parts.append(("var", "{ブレース展開}"))  # 展開した結果は読まない
    return Word(parts, s[start:i]), i


def _read_double(s: str, i: int, parts: list[tuple[str, str]]) -> int:
    n = len(s)
    while i < n:
        c = s[i]
        if c == '"':
            return i + 1
        if c == "\\" and i + 1 < n:
            e = s[i + 1]
            if e in '$`"\\':
                parts.append(("lit", e))
            elif e != "\n":
                parts.append(("lit", "\\" + e))
            i += 2
            continue
        if c == "$":
            i = _read_dollar(s, i, parts)
            continue
        if c == "`":
            j = s.find("`", i + 1)
            if j < 0:
                raise ParseError("閉じていないバッククォート")
            parts.append(("sub", s[i + 1 : j]))
            i = j + 1
            continue
        parts.append(("lit", c))
        i += 1
    raise ParseError("閉じていない引用符")


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Arg:
    value: str
    resolved: bool


_OPAQUE_STRONG = re.compile(
    r"git\b[^\n]*\bpush\b|\bpush\b[^\n]*(?:github\.com|origin|upstream)|gh\b[^\n]*\bpr\b[^\n]*\b(?:merge|ready|close)\b"
    r"|pulls/[^/\s]+/(?:merge|update-branch)|/merges\b|/merge-upstream\b|git/refs|/contents/"
    r"|enablePullRequestAutoMerge|mergePullRequest|enqueuePullRequest"
    r"|markPullRequestReadyForReview|convertPullRequestToDraft|closePullRequest|git-receive-pack",
    re.IGNORECASE,
)
_WRITE_HINT = re.compile(r"push|merge|refs|contents/|enqueue", re.IGNORECASE)
_GRAPHQL_WRITES = re.compile(
    r"\b(enablePullRequestAutoMerge|mergePullRequest|enqueuePullRequest|mergeBranch|createRef|updateRefs?"
    r"|deleteRef|createCommitOnBranch|updatePullRequestBranch|revertPullRequest|createRelease|updateRelease"
    r"|deleteRelease|markPullRequestReadyForReview|convertPullRequestToDraft|closePullRequest)\b",
    re.IGNORECASE,
)
_REST_WRITE_PATH = re.compile(
    r"^(?:pulls/[^/]+/(?:merge|update-branch)|merges|merge-upstream|git/(?:refs|tags|commits|trees|blobs)(?:/.*)?"
    r"|contents(?:/.*)?|releases(?:/.*)?|branches/[^/]+/rename|transfer|tags(?:/.*)?|)$"
)
_REST_PR_PATH = re.compile(r"^pulls/[^/]+$")
_JSON_STATE_CLOSED = re.compile(r'"state"\s*:\s*"closed"', re.IGNORECASE)
_SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish", "mksh"}
_INTERPRETERS = {
    "python",
    "python3",
    "node",
    "nodejs",
    "deno",
    "bun",
    "ruby",
    "perl",
    "php",
    "osascript",
    "lua",
    "tclsh",
    "pwsh",
}
_RESERVED = {
    "!",
    "{",
    "}",
    "then",
    "do",
    "else",
    "elif",
    "if",
    "while",
    "until",
    "fi",
    "done",
    "time",
    "esac",
}
_UV_RUN_WITH_VALUE = {
    "--with",
    "--python",
    "-p",
    "--project",
    "--directory",
    "--package",
    "--extra",
    "--group",
    "--env-file",
    "--with-requirements",
}
_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\+?=(.*)$", re.DOTALL)


@dataclass
class Ctx:
    cwd: str | None
    env: dict[str, str]
    vars: dict[str, str]
    blocked: tuple[str, ...]
    repos: Mapping[str, RepoInfo | None]
    depth: int = 0
    # 値が決まらない変数の、代入の元の文字列（コマンド置換の出力がコマンドになる形を見るため）
    opaque: dict[str, str] = field(default_factory=dict)
    # 同じコマンドの中で git や gh の設定を書き換えた印。書き換え後の宛先は読めない
    dirty: set[str] = field(default_factory=set)
    git_aliases: dict[str, str] = field(
        default_factory=dict
    )  # 同じコマンドの中で定義したもの
    files: Mapping[str, str | None] = field(default_factory=dict)
    script_text: str = (
        ""  # 判定するコマンドの全文（中身の見えない GraphQL のクエリの手掛かり）
    )


def _child(ctx: Ctx, **changes) -> Ctx:
    changes.setdefault("vars", dict(ctx.vars))
    changes.setdefault("depth", ctx.depth + 1)
    return replace(ctx, **changes)


UNKNOWN = "\0"  # 値が決まらないことを表す印


@dataclass
class Cmd:
    words: list[Word]
    redirects: list[Redirect]
    stdin_piped: bool
    pipeline_text: str
    in_pipeline: bool = False
    background: bool = False


@dataclass(frozen=True)
class Stdin:
    """コマンドの標準入力。ヒアドキュメントの本文、パイプなどで中身が分からないか、元のコマンド。"""

    text: str | None = None
    unknown: bool = False
    cmd: Cmd | None = None


def decide(
    command: str,
    cwd: str | None,
    env: Mapping[str, str],
    blocked: tuple[str, ...],
    repos: Mapping[str, RepoInfo | None],
    files: Mapping[str, str | None] | None = None,
) -> Verdict:
    """コマンドの文字列を見て、禁止の宛先へのマージと push なら拒否する。

    files は、GraphQL のクエリのファイル（-F query=@path、--input）の中身を引く表。
    呼び出し側が読んで渡す。読めなければ None。
    """
    blocked = normalize_blocked(blocked)
    seen_repos, seen_files = _Seen(repos), _Seen({} if files is None else files)
    ctx = Ctx(cwd=cwd, env=dict(env), vars={}, blocked=blocked, repos=seen_repos)
    ctx.files = seen_files
    ctx.script_text = command
    try:
        verdict = _decide_script(command, ctx)
    except ParseError:
        verdict = _unparsed(
            command, ctx, "コマンドを解析できない"
        )  # e には入力の文字が入る
    except RecursionError:
        verdict = _unparsed(command, ctx, "入れ子が深すぎる")
    if verdict.allowed or not verdict.unresolved:
        return verdict  # 確定した判定に、手掛かり（git の照会を含む）は要らない
    ctx.cwd = cwd
    return settle(verdict, _evidence(ctx, command, seen_repos, seen_files), blocked)


def _deny(op: str, repo: str, entry: str) -> Verdict:
    """宛先が禁止の宛先と決まった拒否。

    理由の文には、コマンドや設定から取った値（URL、ヘッダ、git -c の値など）を写さない。
    書くのは、何を見たか（op。固定の文）と、設定の一覧に在る禁止の宛先の名前（entry）だけ。
    repo は呼び出し側が決めた宛先で、文には入れない。
    """
    del repo
    return Verdict(
        False,
        f"upstream-guard: {op}を実行前に止めました。宛先が禁止の宛先（{entry}）です。\n{ADVICE}",
    )


def _deny_unresolved(op: str, why: str) -> Verdict:
    return Verdict(
        False,
        f"upstream-guard: {op}を実行前に止めました。{why}ため宛先を判定できず、"
        "コマンドか作業ディレクトリの remote か環境変数に禁止の宛先の語があります。\n"
        f"宛先を明示して（-R owner/repo や remote 名など）実行し直してください。{ADVICE}",
        unresolved=f"{op}の宛先を判定できませんでした（{why}）",
    )


def blocked_terms(blocked: tuple[str, ...]) -> set[str]:
    """「語が出てくるか」を見る語。owner/repo は、全体と owner と repo のどれでも当てる（見逃しを減らす）。"""
    terms: set[str] = set()
    for entry in blocked:
        terms.add(entry.lower())
        terms.update(part.lower() for part in entry.split("/") if part)
    return terms


def mentions_blocked(text: str, blocked: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(term in lowered for term in blocked_terms(blocked))


def settle(verdict: Verdict, evidence: str, blocked: tuple[str, ...]) -> Verdict:
    """宛先を決められなかった拒否を、禁止の宛先の語がどこにも無ければ警告つきの許可にする。"""
    if verdict.allowed or not verdict.unresolved or mentions_blocked(evidence, blocked):
        return verdict
    return Verdict(
        True,
        warning=f"upstream-guard（警告）: {verdict.unresolved}。禁止の宛先の語が見当たらないので、止めずに通します。",
        unresolved=verdict.unresolved,
    )


class _Seen(Mapping):
    """判定の中で引いた値を覚える表（警告にするかを決める手掛かりに使う）。"""

    def __init__(self, inner: Mapping) -> None:
        self.inner = inner
        self.seen: dict = {}

    def get(self, key, default=None):
        value = self.inner.get(key, default)
        self.seen[key] = value
        return value

    def __getitem__(self, key):
        value = self.inner[key]
        self.seen[key] = value
        return value

    def __iter__(self):
        return iter(self.inner)

    def __len__(self) -> int:
        return len(self.inner)


def _evidence(ctx: Ctx, command: str, repos: _Seen, files: _Seen) -> str:
    """禁止の宛先の語を探す範囲: コマンドの全文、値の決まらない変数の代入の元、引いた作業ディレクトリと
    作業ディレクトリの remote（fetch と push の URL は insteadOf を通した後の形）、GH_ と GIT_ の環境変数、
    読んだファイル。"""
    parts = [command, *ctx.opaque.values()]
    if ctx.cwd is not None:
        repos.get(ctx.cwd)
    for info in repos.seen.values():
        if info is None:
            continue
        for remote in info.remotes.values():
            parts += [*remote.fetch_urls, *remote.push_urls, remote.gh_resolved or ""]
        parts += list(info.git_aliases.values())
        parts.append(info.default_push_remote or "")
    for scope in (ctx.env, ctx.vars):
        parts += [v for k, v in scope.items() if k.startswith(("GH_", "GIT_"))]
    parts += [v for v in files.seen.values() if v]
    return "\n".join(parts)


def _opaque(text: str, ctx: Ctx, why: str) -> Verdict:
    """中身を解析できない部分。マージや push の気配があるときだけ止める。"""
    lowered = text.lower()
    # owner/repo の項目は、owner だけの一致では当てない
    names = any(b in lowered for b in ctx.blocked)
    if (names and _WRITE_HINT.search(text)) or _OPAQUE_STRONG.search(text):
        return _deny_unresolved("マージか push に見えるコマンド", why)
    return ALLOW


# コードの中で、子プロセスを起動するか HTTP で外へ出る形
_LAUNCH = re.compile(
    r"subprocess|os\.(?:system|popen|exec|spawn)|pty\.spawn|commands\.getoutput|child_process|execSync"
    r"|execFileSync|spawnSync|\bspawn\(|\bexec(?:File)?\(|\bsystem\s*\(|\bpopen|Open3|IO\.popen|%x[({\[]"
    r"|\bqx[({\[/]|Deno\.Command|Bun\.spawn|\$\.run|\bsh\(|\bzx\b|\$`"
    r"|\bfetch\(|requests\.|urllib|http\.client|httpx|aiohttp|octokit|axios|got\(|Net::HTTP|LWP|HTTP::Tiny",
    re.IGNORECASE,
)


# Ruby と Perl だけは、バッククォートで子プロセスを起動する
_BACKTICK_LAUNCH = re.compile(r"`[^`\n]*\b(?:git|gh|hub|curl)\b[^`\n]*`")


# コードの中に書かれた宛先（github.com の URL、-R と --repo の値）
_EXPLICIT_TARGET = re.compile(
    r"(?:github\.com[/:]|(?<![\w-])-R[\s'\",=]+|--repo[\s'\",=]+)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?(?=[\s'\",)\]/]|$)"
)


def _opaque_code(code: str, ctx: Ctx, why: str, name: str = "") -> Verdict:
    """インタープリタのコード。文やデータに語句があるだけなら通す。

    止めるのは、子プロセスの起動か HTTP の形があり、かつ禁止の宛先の文字列か、
    push・マージのはっきりした形があるときだけ。
    """
    backtick = name.startswith(("ruby", "perl")) and _BACKTICK_LAUNCH.search(code)
    if not (_LAUNCH.search(code) or backtick):
        return ALLOW
    lowered = code.lower()
    if any(b in lowered for b in ctx.blocked):
        return _deny_unresolved("マージか push に見えるコマンド", why)
    if _OPAQUE_STRONG.search(code):
        targets = _EXPLICIT_TARGET.findall(code)
        if targets and not any(blocked_entry(t.lower(), ctx.blocked) for t in targets):
            return ALLOW  # 宛先が書いてあり、どれも禁止の宛先でない
        return _deny_unresolved("マージか push に見えるコマンド", why)
    return ALLOW


def _decide_script(script: str, ctx: Ctx) -> Verdict:
    if ctx.depth > 8:
        raise ParseError("入れ子が深すぎる")
    tokens = tokenize(script)
    cwd_stack: list[str | None] = []
    vars_stack: list[dict[str, str]] = []
    pipeline: list[Cmd] = []
    cur_words: list[Word] = []
    cur_redirects: list[Redirect] = []
    piped = False
    pending: Verdict | None = None  # 宛先を決められなかった最初の拒否
    for tok in tokens + [Op("\n")]:
        if isinstance(tok, Word):
            cur_words.append(tok)
            continue
        if isinstance(tok, Redirect):
            cur_redirects.append(tok)
            continue
        # 演算子で、ここまでの単純コマンドを閉じる
        if cur_words or cur_redirects:
            pipeline.append(Cmd(cur_words, cur_redirects, piped, script))
        cur_words, cur_redirects = [], []
        if tok.value in ("|", "|&"):
            piped = True
            continue
        for cmd in pipeline:
            cmd.in_pipeline = len(pipeline) > 1
            cmd.background = tok.value == "&"
            v = _decide_cmd(cmd, ctx)
            if not v.allowed and v.unresolved:
                pending = pending or v
            elif not v.allowed:
                return v
        pipeline, piped = [], False
        if tok.value == "(":
            cwd_stack.append(ctx.cwd)
            vars_stack.append(dict(ctx.vars))
        elif tok.value == ")" and cwd_stack:
            ctx.cwd = cwd_stack.pop()
            ctx.vars = vars_stack.pop()
    return pending or ALLOW


def _expand(
    word: Word, ctx: Ctx, cmd_env: Mapping[str, str] | None = None
) -> tuple[Arg, Verdict]:
    out = []
    resolved = True
    verdict = ALLOW
    for i, (kind, text) in enumerate(word.parts):
        if kind == "lit":
            if (
                i == 0
                and text == "~"
                and (len(word.parts) == 1 or word.parts[1][1].startswith("/"))
            ):
                home = ctx.env.get("HOME")
                if home:
                    out.append(home)
                    continue
            out.append(text)
        elif kind == "var":
            value = None
            if cmd_env and text in cmd_env:
                value = cmd_env[text]
            elif text in ctx.vars:
                value = ctx.vars[text]
            elif text in ctx.env:
                value = ctx.env[text]
            if value is None or UNKNOWN in value:
                resolved = False
                out.append(UNKNOWN)
            else:
                out.append(value)
        else:  # コマンド置換の中も実行されるので判定する
            v = _decide_script(text, _child(ctx))
            if not v.allowed and verdict.allowed:
                verdict = v
            resolved = False
            out.append("\0")
    return Arg("".join(out), resolved), verdict


def _decide_cmd(cmd: Cmd, ctx: Ctx) -> Verdict:
    args: list[Arg] = []
    for w in cmd.words:
        a, v = _expand(w, ctx)
        if not v.allowed:
            return v
        args.append(a)
    for r in cmd.redirects:
        if r.target is not None:
            target_arg, v = _expand(r.target, ctx)
            if not v.allowed:
                return v
            if r.op in ("<", "<>") and _is_proc_secret_path(
                target_arg.value,
                ctx.cwd,
                allow_glob=not _is_fully_quoted(r.target.raw),
            ):
                return _deny_secret(
                    "/proc 経由のプロセス環境変数・引数の読み取り",
                    _SECRET_PS_ALT,
                )
        if r.heredoc is not None and r.expands:
            parts: list[tuple[str, str]] = []
            _read_double(r.heredoc.replace('"', "'") + '"', 0, parts)
            _, v = _expand(Word(parts), ctx)
            if not v.allowed:
                return v
    stdin_text = None
    for r in reversed(cmd.redirects):
        if r.heredoc is not None:
            stdin_text = r.heredoc
            break
        if r.op == "<<<" and r.target:
            stdin_text = _expand(r.target, ctx)[0].value
            break
        if r.op in ("<", "<>"):
            break
    stdin_redirected = any(r.op in ("<", "<>") for r in cmd.redirects)

    # 先頭の代入。コマンドが続かなければシェルの変数になる
    cmd_env: dict[str, str] = {}
    words = list(cmd.words)
    while args and _ASSIGN.match(words[0].raw):
        name = _ASSIGN.match(words[0].raw).group(1)
        value = args[0].value.split("=", 1)[1] if args[0].resolved else UNKNOWN
        if not args[0].resolved:
            ctx.opaque[name] = words[0].raw
        if "+=" in words[0].raw.split("=", 1)[0] + "=":
            value = _lookup(name, ctx, cmd_env) + value
        cmd_env[name] = value
        args, words = args[1:], words[1:]
    if not args:
        ctx.vars.update(cmd_env)
        return ALLOW
    if (
        args[0].resolved
        and _BARE_VAR.fullmatch(words[0].raw)
        and re.search(r"\s", args[0].value.strip())
    ):
        args = [Arg(w, True) for w in args[0].value.split()] + args[1:]
    stdin = Stdin(stdin_text, cmd.stdin_piped or stdin_redirected, cmd)
    return _decide_argv(args, ctx, cmd_env, stdin=stdin)


_BARE_VAR = re.compile(r"\$\{?[A-Za-z_][A-Za-z0-9_]*\}?")


def _lookup(name: str, ctx: Ctx, cmd_env: Mapping[str, str]) -> str:
    for scope in (cmd_env, ctx.vars, ctx.env):
        if name in scope:
            return scope[name]
    return ""


def _base(value: str) -> str:
    return value.rsplit("/", 1)[-1]


# 引数を読み飛ばして、後ろのコマンドをそのまま実行するもの（名前 → 値を取るオプション）
_PREFIX_WRAPPERS: dict[str, set[str]] = {
    "command": {"-a", "-n", "-w"},
    "builtin": set(),
    "nohup": set(),
    "exec": {"-a"},
    "time": set(),
    "nice": {"-n"},
    "chronic": set(),
    "unbuffer": set(),
    "caffeinate": {"-w"},
    "sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-U", "-r", "-t", "-T"},
    "doas": {"-u", "-C"},
    "stdbuf": {"-i", "-o", "-e"},
    "watch": {"-n", "-d", "--interval"},
    "xargs": {
        "-I",
        "-L",
        "-n",
        "-P",
        "-s",
        "-d",
        "-E",
        "-a",
        "-i",
        "-l",
        "--arg-file",
        "--delimiter",
        "--max-lines",
        "--max-args",
        "--max-procs",
        "--max-chars",
        "--process-slot-var",
    },
    "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "gtimeout": {"-s", "-k", "--signal", "--kill-after"},
    "busybox": set(),
}
_AWKS = {"awk", "gawk", "mawk", "nawk"}


def _shell_builtin(
    name: str, rest: list[Arg], ctx: Ctx, cmd: Cmd | None
) -> Verdict | None:
    """シェルの状態を変える組み込み。該当しなければ None。"""
    if name in ("export", "readonly", "local", "declare", "typeset"):
        if name in ("export", "declare", "typeset"):
            v = _check_shell_var_dump(name, rest)
            if not v.allowed:
                return v
        for a in rest:
            m = _ASSIGN.match(a.value) if a.resolved else None
            if m:
                prior = _lookup(m.group(1), ctx, {}) if "+=" in a.value else ""
                ctx.vars[m.group(1)] = prior + m.group(2)
            elif not a.resolved and "=" in a.value:
                ctx.vars[a.value.split("=", 1)[0]] = UNKNOWN
        return ALLOW
    if name == "unset":
        for a in rest:
            if not a.value.startswith("-"):
                ctx.vars.pop(a.value, None)
                ctx.env.pop(a.value, None)
        return ALLOW
    if name == "trap" and rest:
        if not rest[0].resolved:
            return _opaque(rest[0].value, ctx, "trap の中身が変数で決まる")
        return _decide_script(rest[0].value, _child(ctx))
    if name in ("cd", "pushd"):
        # パイプの中と & で後ろに回した cd は、いまのシェルの場所を変えない
        if cmd is not None and (cmd.stdin_piped or cmd.in_pipeline or cmd.background):
            return ALLOW
        target = next((a for a in rest if not a.value.startswith("-")), None)
        if any(a.value == "-" for a in rest):
            ctx.cwd = None  # cd - の行き先は、前の場所の記録しだいで決まらない
        elif target is None:
            ctx.cwd = ctx.env.get("HOME")
        elif not target.resolved:
            ctx.cwd = None
        else:
            ctx.cwd = _join(ctx.cwd, target.value)
        return ALLOW
    if name == "eval":
        if not all(a.resolved for a in rest):
            return _opaque(
                " ".join(a.value for a in rest), ctx, "eval の中身が変数で決まる"
            )
        ctx.depth += 1
        try:
            return _decide_script(" ".join(a.value for a in rest), ctx)
        finally:
            ctx.depth -= 1
    return None


def _index_of(args: list[Arg], *values: str) -> int | None:
    return next((i for i, a in enumerate(args) if a.value in values), None)


def _unwrap_tool(name: str, rest: list[Arg], ctx: Ctx) -> list[Arg] | Verdict | None:
    """mise exec・uv run・nix develop/shell の中のコマンド。該当しなければ None。"""
    sub = rest[0].value if rest else None
    if name == "mise" and sub in ("exec", "x"):
        dc = _index_of(rest, "-c", "--command")
        if dc is not None and dc + 1 < len(rest):
            if not rest[dc + 1].resolved:
                return _opaque(
                    rest[dc + 1].value, ctx, "mise exec -c の中身が変数で決まる"
                )
            return _decide_script(rest[dc + 1].value, _child(ctx))
        dd = _index_of(rest, "--")
        return ALLOW if dd is None else rest[dd + 1 :]
    if name == "uv" and sub == "run":
        return _skip_opts(rest[1:], with_value=_UV_RUN_WITH_VALUE)
    if name == "nix" and sub in ("develop", "shell"):
        dc = _index_of(rest, "-c", "--command")
        return ALLOW if dc is None else rest[dc + 1 :]
    return None


def _unresolved_head(args: list[Arg], ctx: Ctx, cmd: Cmd | None) -> Verdict:
    """実行ファイルの名前が決まらないとき。引数の文ではなく、語の位置と変数の中身で見る。

    止めるのは、(a) 先頭の語（サブコマンドの位置）が push・merge などの形のとき、
    (b) 名前を決める変数やコマンド置換の中身が git や gh の push・マージに見えるとき。
    """
    why = "実行ファイルの名前が変数やコマンド置換で決まる"
    words = [a.value for a in args[1:] if not a.value.startswith("-")][:3]
    if any(w in ("push", "send-pack", "merge") for w in words) or words[:1] == ["api"]:
        return _deny_unresolved("マージか push に見えるコマンド", why)
    head_raw = ""
    if cmd is not None and len(cmd.words) >= len(args):
        head_raw = cmd.words[len(cmd.words) - len(args)].raw
    names = re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", head_raw)
    text = "\n".join([head_raw] + [ctx.opaque[n] for n in names if n in ctx.opaque])
    if _OPAQUE_STRONG.search(text):
        return _deny_unresolved("マージか push に見えるコマンド", why)
    return ALLOW


# 解析できなかった文字列の中で、git・gh・hub・curl がコマンドの位置に現れうるところ
_COMMAND_POSITION = re.compile(
    r"(?:^|[;&|(\n`{]|\$\()\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*"
    r"(?:(?:sudo|env|command|exec|nohup|time|xargs|timeout\s+\S+)\s+)*(?:\S*/)?(?:git|gh|hub|curl)\b"
)


def _unparsed(text: str, ctx: Ctx, why: str) -> Verdict:
    """解析に失敗したとき。git や gh が実行ファイルとして現れうる場合に限って止める。"""
    for m in _COMMAND_POSITION.finditer(text):
        tail = text[m.start() :]
        if re.search(r"\b(push|merge|api|send-pack|graphql)\b", tail):
            return _deny_unresolved("マージか push に見えるコマンド", why)
    return ALLOW


def _is_command_lookup(rest: list[Arg]) -> bool:
    """POSIX `command -v` / `command -V`（`-pv`/`-pV` 等の結合含む）はコマンドを実行せず照会のみ行う。"""
    for a in rest:
        v = a.value
        if v == "--" or not v.startswith("-") or v == "-":
            break
        if not v.startswith("--") and ("v" in v[1:] or "V" in v[1:]):
            return True
    return False


def _decide_argv(
    args: list[Arg],
    ctx: Ctx,
    cmd_env: dict[str, str],
    *,
    stdin: Stdin | None = None,
    args_unknown: bool = False,
) -> Verdict:
    stdin = stdin or Stdin()
    cmd = stdin.cmd
    while args:
        head = args[0]
        if not head.resolved:
            return _unresolved_head(args, ctx, cmd)
        name = _base(head.value)
        rest = args[1:]
        if head.value in _RESERVED or head.value == "coproc":
            args = rest
            continue
        if head.value == "function":
            args = rest[1:]  # function NAME { ... }
            continue
        builtin = _shell_builtin(name, rest, ctx, cmd)
        if builtin is not None:
            return builtin
        if name == "env":
            if args_unknown:
                return _deny_secret("動的引数付きの env 実行", _SECRET_ENV_ALT)
            if _env_is_info_only(rest):
                return ALLOW
            ctx = _env_without(ctx, rest)
            args, chdir, split = _strip_env(rest, cmd_env)
            if chdir is not None:
                ctx = _with_cwd(ctx, chdir)
            if split is not None:
                if _ENV_SPLIT_UNSUPPORTED.search(split):
                    return _deny_secret(
                        "env -S の特殊エスケープを含むコマンド分割", _SECRET_ENV_ALT
                    )
                try:
                    split_args = [Arg(w, True) for w in shlex.split(split)] + list(args)
                except ValueError:
                    return _deny_secret(
                        "env -S の解析不能なコマンド分割", _SECRET_ENV_ALT
                    )
                if _env_is_info_only(split_args):
                    return ALLOW
                ctx = _env_without(ctx, split_args)
                args, chdir2, _ = _strip_env(split_args, cmd_env)
                if chdir2 is not None:
                    ctx = _with_cwd(ctx, chdir2)
            if not args:
                return _deny_secret("env による環境変数一覧の表示", _SECRET_ENV_ALT)
            continue
        if name == "command" and _is_command_lookup(rest):
            return ALLOW
        if name in _PREFIX_WRAPPERS:
            args = _skip_opts(rest, with_value=_PREFIX_WRAPPERS[name])
            if name in ("timeout", "gtimeout"):
                args = args[1:]  # DURATION
            args_unknown = args_unknown or name == "xargs"
            continue
        unwrapped = _unwrap_tool(name, rest, ctx)
        if isinstance(unwrapped, Verdict):
            return unwrapped
        if unwrapped is not None:
            args = unwrapped
            continue
        return _decide_tool(name, args, ctx, cmd_env, stdin, args_unknown)
    return ALLOW


def _decide_tool(
    name: str,
    args: list[Arg],
    ctx: Ctx,
    cmd_env: dict[str, str],
    stdin: Stdin,
    args_unknown: bool,
) -> Verdict:
    """包みを剥がしたあとの、実際に動くコマンドを判定する。"""
    rest = args[1:]
    secret_verdict = _decide_secret_exposure(
        name, rest, ctx.cwd, args_unknown=args_unknown
    )
    if not secret_verdict.allowed:
        return secret_verdict
    if name == "parallel":  # 引数をコマンドとして実行する
        return _opaque(
            " ".join(a.value for a in rest), ctx, "parallel の中身は解析しない"
        )
    if name in _AWKS:
        text = " ".join(a.value for a in rest)
        # awk が外のコマンドを起動するのは system() と、print | "cmd"、"cmd" | getline
        launch = re.search(r"system\s*\(|\|\s*\"|\"\s*\|\s*getline|\|&", text)
        return _opaque(text, ctx, f"{name} の中身は解析しない") if launch else ALLOW
    if name in ("find", "fd"):
        return _decide_find(rest, ctx, cmd_env)
    if name in _SHELLS:
        return _decide_shell(rest, ctx, cmd_env, stdin)
    if name in _INTERPRETERS or re.fullmatch(r"python3(\.\d+)?|ruby\d*|perl\d*", name):
        return _decide_interpreter(name, rest, ctx, stdin)
    if name in ("git", "hub") or name.startswith("git-"):
        return _decide_git(args, ctx, cmd_env, args_unknown)
    if name == "gh":
        return _decide_gh(rest, ctx, cmd_env, args_unknown, stdin)
    if name in ("curl", "wget", "http", "https", "xh", "xhs"):
        return _decide_http(name, rest, ctx, stdin)
    return ALLOW


_INLINE_CODE_FLAGS = {"-c", "-e", "-E", "-r", "--eval", "-p", "--print", "eval"}


def _decide_interpreter(
    name: str,
    args: list[Arg],
    ctx: Ctx,
    stdin: Stdin,
) -> Verdict:
    why = f"{name} のコードの中は解析しない"
    inline = any(a.value in _INLINE_CODE_FLAGS for a in args)
    if inline:
        return _opaque_code(" ".join(a.value for a in args), ctx, why, name)
    script = next((a for a in args if not a.value.startswith("-")), None)
    if script is not None and script.value != "-":
        return ALLOW  # スクリプトのファイルの中身は読まない（残る穴）
    code = " ".join(a.value for a in args)
    if stdin.text:
        code += "\n" + stdin.text
    elif stdin.unknown and stdin.cmd is not None:
        code += "\n" + stdin.cmd.pipeline_text
    return _opaque_code(code, ctx, why, name)


def _join(cwd: str | None, path: str) -> str | None:
    if path.startswith("/"):
        return os.path.normpath(path)
    if cwd is None:
        return None
    return os.path.normpath(os.path.join(cwd, path))


def _with_cwd(ctx: Ctx, path: str | None) -> Ctx:
    cwd = None if path is None else _join(ctx.cwd, path)
    return replace(ctx, cwd=cwd)


def _skip_opts(args: list[Arg], with_value: set[str]) -> list[Arg]:
    i = 0
    while i < len(args):
        v = args[i].value
        if v == "--":
            return args[i + 1 :]
        if not v.startswith("-") or v == "-":
            break
        if v in with_value:
            i += 2
            continue
        i += 1
    return args[i:]


def _env_without(ctx: Ctx, args: list[Arg]) -> Ctx:
    """env -i と env -u NAME で、後ろのコマンドに渡らない環境変数を判定からも消す。"""
    unset: set[str] = set()
    clear = False
    for i, a in enumerate(args):
        v = a.value
        if v in ("-i", "--ignore-environment", "-"):
            clear = True
        elif v in ("-u", "--unset") and i + 1 < len(args):
            unset.add(args[i + 1].value)
        elif v.startswith("--unset="):
            unset.add(v.split("=", 1)[1])
        elif v.startswith("-u") and len(v) > 2:
            unset.add(v[2:])
        elif not v.startswith("-") and not _ASSIGN.match(v):
            break
    if not clear and not unset:
        return ctx
    if clear:
        return replace(ctx, env={}, vars={})
    env = {k: v for k, v in ctx.env.items() if k not in unset}
    shell_vars = {k: v for k, v in ctx.vars.items() if k not in unset}
    return replace(ctx, env=env, vars=shell_vars)


def _strip_env(
    args: list[Arg], cmd_env: dict[str, str]
) -> tuple[list[Arg], str | None, str | None]:
    chdir: str | None = None
    split: str | None = None
    i = 0
    while i < len(args):
        v = args[i].value
        if v == "--":
            i += 1
            break
        if v in ("-u", "--unset") and i + 1 < len(args):
            cmd_env.pop(args[i + 1].value, None)
            i += 2
            continue
        if v in ("-C", "--chdir") and i + 1 < len(args):
            chdir = args[i + 1].value if args[i + 1].resolved else None
            i += 2
            continue
        if v.startswith("--chdir="):
            chdir = v.split("=", 1)[1] if args[i].resolved else None
            i += 1
            continue
        if v in ("-S", "--split-string") and i + 1 < len(args):
            split = args[i + 1].value
            i += 2
            continue
        if v.startswith("--split-string="):
            split = v.split("=", 1)[1]
            i += 1
            continue
        if v.startswith("-S") and len(v) > 2:
            split = v[2:]
            i += 1
            continue
        if v.startswith("-"):
            i += 1
            continue
        m = _ASSIGN.match(v) if args[i].resolved else None
        if m:
            cmd_env[m.group(1)] = m.group(2)
            i += 1
            continue
        break
    rest = args[i:]
    if split is not None:
        return rest, chdir, split
    return rest, chdir, None


def _decide_find(args: list[Arg], ctx: Ctx, cmd_env: dict[str, str]) -> Verdict:
    i = 0
    while i < len(args):
        if args[i].value in (
            "-exec",
            "-execdir",
            "-ok",
            "-okdir",
            "-x",
            "--exec",
            "-X",
            "--exec-batch",
        ):
            j = i + 1
            while j < len(args) and args[j].value not in (";", "+"):
                j += 1
            where = ctx
            if args[i].value in ("-execdir", "-okdir"):
                where = _child(ctx, cwd=None, depth=ctx.depth)
            v = _decide_argv(args[i + 1 : j], where, dict(cmd_env), args_unknown=True)
            if not v.allowed:
                return v
            i = j
        i += 1
    return ALLOW


def _decide_shell(
    args: list[Arg],
    ctx: Ctx,
    cmd_env: dict[str, str],
    stdin: Stdin,
) -> Verdict:
    i = 0
    script: str | None = None
    script_file: Arg | None = None
    while i < len(args):
        v = args[i].value
        if v in ("-o", "+o", "-O", "+O"):
            i += 2
            continue
        if v.startswith("-") and len(v) > 1 and not v.startswith("--") and "c" in v[1:]:
            if i + 1 < len(args) and args[i + 1].value == "--":
                i += 1
            if i + 1 < len(args):
                if not args[i + 1].resolved:
                    return _opaque(
                        args[i + 1].value, ctx, "シェルに渡す文字列が変数で決まる"
                    )
                script = args[i + 1].value
            break
        if v.startswith(("-", "+")):
            i += 1
            continue
        script_file = args[i]
        break
    sub = _child(ctx)
    sub.vars.update(cmd_env)
    if script is not None:
        return _decide_script(script, sub)
    if script_file is not None:
        return ALLOW  # スクリプトのファイルの中身は読まない（残る穴）
    if stdin.text is not None:
        return _decide_script(stdin.text, sub)
    if stdin.unknown and stdin.cmd is not None:
        why = "シェルへ標準入力で流し込むコマンドは解析しない"
        return _opaque(stdin.cmd.pipeline_text, ctx, why)
    return ALLOW


# --- git -------------------------------------------------------------------

_GIT_GLOBAL_WITH_VALUE = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--config-env",
    "--exec-path",
}


@dataclass
class GitCall:
    """git の 1 回の呼び出しで、宛先を決めるのに使う値。"""

    location: str | None
    location_unknown: bool
    info: RepoInfo | None
    inline_config: list[str]
    cmd_env: Mapping[str, str]

    def unreadable(self) -> Verdict | None:
        if self.location_unknown or self.location is None:
            return _deny_unresolved("git push", "作業ディレクトリを決められない")
        if self.info is None:
            where = self.location.removeprefix(GIT_DIR_PREFIX)
            return _deny_unresolved("git push", f"{where} の git の設定を読めない")
        return None


def _parse_git_globals(
    rest: list[Arg], ctx: Ctx, cmd_env: Mapping[str, str]
) -> tuple[GitCall, list[Arg]]:
    """git の前置きのオプション（-C、--git-dir、-c）を読み、残りを返す。

    -C は順番に関係なく、相対の --git-dir と GIT_DIR の解決に効く（git の -C の説明のとおり）。
    """
    workdir: str | None = ctx.cwd
    git_dir = cmd_env.get("GIT_DIR", ctx.vars.get("GIT_DIR", ctx.env.get("GIT_DIR")))
    location_unknown = git_dir is not None and UNKNOWN in git_dir
    inline_config: list[str] = []
    i = 0
    while i < len(rest) and rest[i].value.startswith("-"):
        key, eq, val = rest[i].value.partition("=")
        resolved = rest[i].resolved
        if key in _GIT_GLOBAL_WITH_VALUE and not eq:
            if i + 1 >= len(rest):
                break
            val, resolved = rest[i + 1].value, rest[i + 1].resolved
            i += 1
        i += 1
        if key in ("-C", "--git-dir") and not resolved:
            location_unknown = True
        elif key == "-C":
            workdir = _join(workdir, val)  # 絶対パスなら cwd が無くても場所になる
        elif key == "--git-dir":
            git_dir = val
        elif key in ("-c", "--config-env"):
            inline_config.append(val if resolved else UNKNOWN + val)
            if key == "--config-env":
                inline_config.append(UNKNOWN + "config-env")
    location = workdir
    if git_dir is not None and workdir is not None:
        location = GIT_DIR_PREFIX + _join(workdir, git_dir)
    elif git_dir is not None and git_dir.startswith("/"):
        location = GIT_DIR_PREFIX + os.path.normpath(git_dir)
    info = None if location_unknown or location is None else ctx.repos.get(location)
    return GitCall(location, location_unknown, info, inline_config, cmd_env), rest[i:]


def _alias_ctx(call: GitCall, ctx: Ctx) -> Ctx:
    """シェル形式のエイリアスを判定する場所。git は選んだ場所（-C）で、GIT_DIR を渡して実行する。"""
    if call.location_unknown or call.location is None:
        return _child(ctx, cwd=None)
    if call.location.startswith(GIT_DIR_PREFIX):
        git_dir = call.location.removeprefix(GIT_DIR_PREFIX)
        return _child(ctx, env={**ctx.env, "GIT_DIR": git_dir})
    return _child(ctx, cwd=call.location)


_GIT_BUILTIN_CMDS = {"push", "send-pack", "subtree", "lfs", "config", "remote"}


def _expand_git_alias(sub: list[Arg], call: GitCall, ctx: Ctx) -> list[Arg] | Verdict:
    """git のエイリアスを展開する（設定、-c alias.x=...、GIT_CONFIG_*、同じコマンドの中での定義）。

    Git と同じく、組み込みコマンド（push など）と同名のエイリアスは展開しない。
    """
    aliases = {**(call.info.git_aliases if call.info else {}), **ctx.git_aliases}
    env_entries, _ = _parse_git_env_config({**ctx.env, **ctx.vars, **call.cmd_env})
    for k, val in env_entries:
        if k.lower().startswith("alias."):
            aliases[k[6:]] = val
    for c in call.inline_config:
        k, _, val = c.partition("=")
        if k.lower().startswith("alias."):
            aliases[k[6:]] = val
    seen = set()
    while (
        sub
        and sub[0].resolved
        and sub[0].value not in _GIT_BUILTIN_CMDS
        and sub[0].value in aliases
        and sub[0].value not in seen
    ):
        seen.add(sub[0].value)
        expansion = aliases[sub[0].value]
        if UNKNOWN in expansion:
            return _deny_unresolved("git のエイリアス", "エイリアスの値が変数で決まる")
        if expansion.startswith("!"):
            script = (
                expansion[1:] + " " + " ".join(shlex.quote(a.value) for a in sub[1:])
            )
            return _decide_script(script, _alias_ctx(call, ctx))
        try:
            sub = [Arg(w, True) for w in shlex.split(expansion)] + sub[1:]
        except ValueError:
            return _deny_unresolved("git のエイリアス", "エイリアスを解析できない")
    return sub


def _decide_git(
    args: list[Arg], ctx: Ctx, cmd_env: dict[str, str], args_unknown: bool
) -> Verdict:
    name = _base(args[0].value)
    call, sub = _parse_git_globals(args[1:], ctx, cmd_env)
    if name.startswith("git-") and name != "git-receive-pack":
        sub = [Arg(name[4:], True)] + args[1:]
    expanded = _expand_git_alias(sub, call, ctx)
    if isinstance(expanded, Verdict):
        return expanded
    sub = expanded
    if not sub:
        return ALLOW
    if not sub[0].resolved:
        return _deny_unresolved("git のコマンド", "git のサブコマンドが変数で決まる")
    op = sub[0].value
    second = sub[1].value if len(sub) > 1 else None
    if name == "hub" and op == "api":
        return _decide_gh(sub, ctx, cmd_env, args_unknown)
    _mark_git_config_write(op, sub[1:], ctx)
    if op == "push":
        return _decide_git_push(sub[1:], ctx, call, args_unknown)
    if op == "subtree" and second == "push":
        return _decide_git_push(sub[2:], ctx, call, args_unknown, subtree=True)
    if op == "send-pack" or (op == "lfs" and second == "push"):
        label = "git send-pack" if op == "send-pack" else "git lfs push"
        positional = [
            a
            for a in sub[1 if op == "send-pack" else 2 :]
            if not a.value.startswith("-")
        ]
        if not positional:
            return _deny_unresolved(label, "宛先が書かれていない")
        risk = _push_config_risk(call.inline_config, cmd_env, ctx)
        return (
            risk if not risk.allowed else _check_push_target(positional[0], ctx, call)
        )
    return ALLOW


_PUSH_WITH_VALUE = {"--repo", "-o", "--push-option", "--receive-pack", "--exec"}
_GIT_CONFIG_READ = {
    "--get",
    "--get-all",
    "--get-regexp",
    "--get-urlmatch",
    "--list",
    "-l",
    "get",
    "list",
}
_PUSH_CONFIG_KEY = re.compile(
    r"^(remote|branch|url|alias|include|includeif)\.", re.IGNORECASE
)
_ENV_PUSH_CONFIG_KEY = re.compile(
    r"^(remote|branch|url|include|includeif)\.", re.IGNORECASE
)


def _parse_git_env_config(
    env: Mapping[str, str],
) -> tuple[list[tuple[str, str]], str | None]:
    """GIT_CONFIG_COUNT と GIT_CONFIG_PARAMETERS から (key, value) の組を取り出す。"""
    entries: list[tuple[str, str]] = []
    raw_count = env.get("GIT_CONFIG_COUNT")
    if raw_count is not None and raw_count != "":
        if UNKNOWN in raw_count:
            return [], "GIT_CONFIG_COUNT が変数で決まる"
        try:
            count = int(raw_count)
        except ValueError:
            return [], "GIT_CONFIG_COUNT を解析できない"
        if count < 0 or count > 1000:
            return [], "GIT_CONFIG_COUNT を解析できない"
        for i in range(count):
            key = env.get(f"GIT_CONFIG_KEY_{i}")
            if not key or UNKNOWN in key:
                return [], "GIT_CONFIG_KEY_* を読めない"
            entries.append((key, env.get(f"GIT_CONFIG_VALUE_{i}", "")))
    raw_params = env.get("GIT_CONFIG_PARAMETERS")
    if raw_params is not None and raw_params.strip() != "":
        if UNKNOWN in raw_params:
            return [], "GIT_CONFIG_PARAMETERS が変数で決まる"
        try:
            tokens = shlex.split(raw_params)
        except ValueError:
            return [], "GIT_CONFIG_PARAMETERS を解析できない"
        for tok in tokens:
            k, _, v = tok.partition("=")
            if not k:
                return [], "GIT_CONFIG_PARAMETERS を解析できない"
            entries.append((k, v))
    return entries, None


def _mark_git_config_write(op: str, args: list[Arg], ctx: Ctx) -> None:
    """同じコマンドの中で、push 先に効く設定を書き換えたら印を付ける。"""
    values = [a.value for a in args]
    if op == "config" and not any(v in _GIT_CONFIG_READ for v in values):
        positional = [a for a in args if not a.value.startswith("-")]
        if positional[:1] and positional[0].value in ("set", "unset"):
            positional = positional[1:]
        key = positional[0] if positional else None
        if (
            key is not None
            and key.resolved
            and len(positional) >= 2
            and key.value.lower().startswith("alias.")
        ):
            ctx.git_aliases[key.value[6:]] = positional[1].value
        writes = len(positional) >= 2 or "--unset" in values or "--unset-all" in values
        if writes and (
            key is None or not key.resolved or _PUSH_CONFIG_KEY.match(key.value)
        ):
            ctx.dirty.add("git config")
    if op == "remote" and values[:1] and values[0] in ("add", "set-url", "rename"):
        ctx.dirty.add("git remote " + values[0])


def _push_config_risk(
    inline_config: list[str], cmd_env: Mapping[str, str], ctx: Ctx
) -> Verdict:
    """-c や環境変数や同じコマンドの中での設定の書き換えで、push 先が変わりうるか。"""
    for c in inline_config:
        lowered = c.lower()
        entry = next((b for b in ctx.blocked if b in lowered), None)
        if entry:
            return _deny("git push", c.lstrip(UNKNOWN).partition("=")[2] or c, entry)
        if c.startswith(UNKNOWN) or _PUSH_CONFIG_KEY.match(c):
            return _deny_unresolved(
                "git push", "git -c で push 先に効く設定を差し替えている"
            )
    effective_env = {**ctx.env, **ctx.vars, **cmd_env}
    env_entries, env_err = _parse_git_env_config(effective_env)
    if env_err is not None:
        return _deny_unresolved("git push", env_err)
    for key, val in env_entries:
        lowered = f"{key}={val}".lower()
        if _ENV_PUSH_CONFIG_KEY.match(key):
            entry = next((b for b in ctx.blocked if b in lowered), None)
            if entry:
                return _deny("git push", val or key, entry)
            return _deny_unresolved(
                "git push", "GIT_CONFIG_* で push 先に効く設定を差し替えている"
            )
        if key.lower().startswith("http."):
            entry = next((b for b in ctx.blocked if b in lowered), None)
            if entry:
                return _deny("git push", val or key, entry)
    if ctx.dirty:
        why = (
            f"同じコマンドの中で設定を書き換えている（{', '.join(sorted(ctx.dirty))}）"
        )
        return _deny_unresolved("git push", why)
    return ALLOW


def _split_push_args(args: list[Arg], subtree: bool) -> tuple[list[Arg], Arg | None]:
    """git push の引数から、位置引数と --repo の値を取り出す。"""
    repo_arg: Arg | None = None
    positional: list[Arg] = []
    i = 0
    while i < len(args):
        v = args[i].value
        if v == "--":
            positional.extend(args[i + 1 :])
            break
        key, eq, val = v.partition("=")
        if key == "--repo":
            if eq:
                repo_arg = Arg(val, args[i].resolved)
            elif i + 1 < len(args):
                repo_arg = args[i + 1]
                i += 1
        elif (subtree and key in ("-P", "--prefix", "-m", "--message") and not eq) or (
            key in _PUSH_WITH_VALUE and not eq
        ):
            i += 1
        elif not v.startswith("-") or v == "-":
            positional.append(args[i])
        i += 1
    return positional, repo_arg


def _decide_git_push(
    args: list[Arg], ctx: Ctx, call: GitCall, args_unknown: bool, subtree: bool = False
) -> Verdict:
    positional, repo_arg = _split_push_args(args, subtree)
    risk = _push_config_risk(call.inline_config, call.cmd_env, ctx)
    if not risk.allowed:
        return risk
    target = positional[0] if positional else repo_arg
    if target is None and args_unknown:
        return _deny_unresolved("git push", "宛先が標準入力などから渡される")
    if target is None:
        unreadable = call.unreadable()
        if unreadable is not None:
            return unreadable
        if call.info.default_push_remote is None:
            return _deny_unresolved("git push", "既定の push 先を決められない")
        target = Arg(call.info.default_push_remote, True)
    return _check_push_target(target, ctx, call)


def _check_push_target(target: Arg, ctx: Ctx, call: GitCall) -> Verdict:
    if not target.resolved:
        return _deny_unresolved("git push", "宛先が変数やコマンド置換で決まる")
    value = target.value
    if looks_like_url(value):
        repo = repo_from_url(value)
        if repo is None:
            return _deny_unresolved("git push", "URL から宛先を読めない")
        entry = blocked_entry(repo, ctx.blocked)
        return _deny("git push", repo, entry) if entry else ALLOW
    if looks_like_path(value):
        return ALLOW  # 手元のディレクトリへの push
    unreadable = call.unreadable()
    if unreadable is not None:
        return unreadable
    remote = call.info.remotes.get(value)
    if remote is None:
        return _deny_unresolved("git push", "名前の remote が見つからない")
    if not remote.readable:
        return _deny_unresolved("git push", "remote の URL を読めない")
    for url in remote.fetch_urls + remote.push_urls:
        repo = repo_from_url(url)
        entry = repo and blocked_entry(repo, ctx.blocked)
        if entry:
            return _deny("git push（remote の URL）", repo, entry)
    return ALLOW


# --- gh --------------------------------------------------------------------

_GH_WITH_VALUE = {
    "-R", "--repo", "-X", "--method", "-f", "--raw-field", "-F", "--field", "-H", "--header", "--input",
    "-q", "--jq", "-t", "--template", "--cache", "-p", "--preview", "--hostname", "-b", "--body",
    "--subject", "--body-file", "--match-head-commit", "-A", "--author-email", "--title", "-B", "--base",
    "--head", "-a", "--assignee", "-l", "--label", "-m", "--milestone", "--notes", "--notes-file",
    "--target", "-n", "--notes-start-tag", "--discussion-category", "-s", "--source", "-r", "--reviewer",
    "-e", "--editor", "--json", "-L", "--limit", "-S", "--search", "--state", "--branch", "-c", "--comment",
    "-w", "--web",
}  # fmt: skip
_GH_BOOL = {"-w", "--web", "-c", "--comment", "-e", "--editor"}


@dataclass
class GhArgs:
    positional: list[Arg]
    flags: dict[str, list[Arg]]
    flag_order: list[tuple[str, Arg]] = field(default_factory=list)


def _gh_takes_value(flag: str, group: str | None) -> bool:
    takes = flag in _GH_WITH_VALUE and flag not in _GH_BOOL
    if group == "pr" and flag in (
        "-d",
        "--delete-branch",
        "--auto",
        "--admin",
        "--squash",
        "--merge",
        "--rebase",
        "-s",
        "-m",
        "-r",
        "--disable-auto",
        "-f",
        "--fill",
    ):
        return False
    if group == "pr" and flag in (
        "-t",
        "--subject",
        "-b",
        "--body",
        "-F",
        "--body-file",
        "-A",
        "-c",
        "--comment",
    ):
        return True
    return takes


def _parse_gh(args: list[Arg], group: str | None = None) -> GhArgs:
    positional: list[Arg] = []
    flags: dict[str, list[Arg]] = {}
    flag_order: list[tuple[str, Arg]] = []

    def record(key: str, val: Arg) -> None:
        flags.setdefault(key, []).append(val)
        flag_order.append((key, val))

    i = 0
    while i < len(args):
        v = args[i].value
        if v == "--":
            positional.extend(args[i + 1 :])
            break
        if v.startswith("--") and "=" in v:
            k, _, val = v.partition("=")
            record(k, Arg(val, args[i].resolved))
            i += 1
            continue
        if v.startswith("--"):
            if _gh_takes_value(v, group) and i + 1 < len(args):
                record(v, args[i + 1])
                i += 2
            else:
                record(v, Arg("", True))
                i += 1
            continue
        if v.startswith("-") and v != "-":
            letters = v[1:]
            consumed_next = False
            j = 0
            while j < len(letters):
                short = "-" + letters[j]
                rest = letters[j + 1 :]
                if rest.startswith("="):
                    record(short, Arg(rest[1:], args[i].resolved))
                    break
                if _gh_takes_value(short, group):
                    if rest:
                        record(short, Arg(rest, args[i].resolved))
                    elif i + 1 < len(args):
                        record(short, args[i + 1])
                        consumed_next = True
                    else:
                        record(short, Arg("", True))
                    break
                record(short, Arg("", True))
                j += 1
            i += 2 if consumed_next else 1
            continue
        positional.append(args[i])
        i += 1
    return GhArgs(positional, flags, flag_order)


def _gh_flag(p: GhArgs, *names: str) -> Arg | None:
    name_set = set(names)
    for k, arg in reversed(p.flag_order):
        if k in name_set:
            return arg
    for n in names:
        if n in p.flags:
            return p.flags[n][-1]
    return None


def _gh_target(
    p: GhArgs, ctx: Ctx, cmd_env: dict[str, str], op: str, explicit: Arg | None = None
) -> Verdict:
    """gh の宛先を決めて判定する。"""
    candidates: list[str] = []
    if explicit is not None:
        if not explicit.resolved:
            return _deny_unresolved(op, "宛先が変数やコマンド置換で決まる")
        r = repo_from_gh_arg(explicit.value)
        if r is None:
            return _deny_unresolved(op, "引数から宛先を読めない")
        candidates = [r]
    if not candidates:
        for flag in p.flags.get("-R", []) + p.flags.get("--repo", []):
            if not flag.resolved:
                return _deny_unresolved(op, "-R の値が変数やコマンド置換で決まる")
            r = repo_from_gh_arg(flag.value)
            if r is None:
                return _deny_unresolved(op, "-R の値から宛先を読めない")
            candidates.append(r)
    if not candidates:
        candidates_or_verdict = _gh_default(ctx, cmd_env, op)
        if isinstance(candidates_or_verdict, Verdict):
            return candidates_or_verdict
        candidates = candidates_or_verdict
    for r in candidates:
        e = blocked_entry(r, ctx.blocked)
        if e:
            return _deny(op, r, e)
    return ALLOW


def _gh_default(ctx: Ctx, cmd_env: dict[str, str], op: str) -> list[str] | Verdict:
    if ctx.dirty:
        why = (
            f"同じコマンドの中で設定を書き換えている（{', '.join(sorted(ctx.dirty))}）"
        )
        return _deny_unresolved(op, why)
    gh_repo = cmd_env.get("GH_REPO", ctx.vars.get("GH_REPO", ctx.env.get("GH_REPO")))
    if gh_repo:
        r = repo_from_gh_arg(gh_repo)
        if r is None:
            return _deny_unresolved(op, "GH_REPO の値から宛先を読めない")
        return [r]
    if ctx.cwd is None:
        return _deny_unresolved(op, "作業ディレクトリを決められない")
    info = ctx.repos.get(ctx.cwd)
    if info is None:
        return _deny_unresolved(op, f"{ctx.cwd} の git の設定を読めない")
    return gh_default_repos(info) or _deny_unresolved(
        op, "作業ディレクトリに GitHub の remote がない"
    )


def gh_default_repos(info: RepoInfo) -> list[str]:
    """gh が既定にする宛先の候補。set-default があればそれ、なければ全 remote。"""
    for remote in info.remotes.values():
        if remote.gh_resolved:
            if remote.gh_resolved == "base":
                repos = [repo_from_url(u) for u in remote.fetch_urls]
            else:
                repos = [repo_from_gh_arg(remote.gh_resolved)]
            found = [r for r in repos if r]
            if found:
                return found
    out = []
    for remote in info.remotes.values():
        for u in remote.fetch_urls:
            r = repo_from_url(u)
            if r and r not in out:
                out.append(r)
    return out


def _gh_pr_is_draft(p: GhArgs) -> bool:
    """gh pr create に有効な --draft / -d が付いているか。"""
    draft = _gh_flag(p, "--draft", "-d")
    if draft is None or not draft.resolved:
        return False
    return draft.value.strip().lower() in ("", "true", "1", "yes")


def _decide_gh(
    args: list[Arg],
    ctx: Ctx,
    cmd_env: dict[str, str],
    args_unknown: bool,
    stdin: Stdin | None = None,
) -> Verdict:
    first_pass = _parse_gh(args)
    if not first_pass.positional:
        return ALLOW
    first = first_pass.positional[0]
    if not first.resolved:
        return _deny_unresolved("gh のコマンド", "gh のサブコマンドが変数で決まる")
    group = first.value
    p = _parse_gh(args, group)
    pos = p.positional
    sub = pos[1].value if len(pos) > 1 else None
    if group == "repo" and sub == "set-default":
        ctx.dirty.add("gh repo set-default")
        return ALLOW
    if group == "pr" and sub in ("merge", "update-branch", "ready", "close"):
        op = f"gh pr {sub}"
        explicit = None
        # 番号とブランチ名は既定の宛先の PR を指す。URL のときだけ URL の宛先
        if (
            len(pos) > 2
            and (
                "://" in pos[2].value or pos[2].value.lower().startswith("github.com/")
            )
            or len(pos) > 2
            and not pos[2].resolved
            and _gh_flag(p, "-R", "--repo") is None
        ):
            explicit = pos[2]
        if args_unknown and len(pos) <= 2:
            explicit = Arg("", False) if _gh_flag(p, "-R", "--repo") is None else None
        return _gh_target(p, ctx, cmd_env, op, explicit)
    if group == "pr" and sub == "create":
        if not _gh_pr_is_draft(p):
            return _gh_target(p, ctx, cmd_env, "gh pr create（--draft なし）")
        return ALLOW
    if group == "repo" and sub == "sync":
        if len(pos) > 2:
            return _gh_target(p, ctx, cmd_env, "gh repo sync", pos[2])
        return ALLOW  # 宛先がなければ手元のリポジトリだけを更新する
    if group == "repo" and sub == "rename":
        return _gh_target(p, ctx, cmd_env, "gh repo rename")  # 引数は新しい名前
    if group == "repo" and sub in ("delete", "archive"):
        return _gh_target(
            p, ctx, cmd_env, f"gh repo {sub}", pos[2] if len(pos) > 2 else None
        )
    if group == "release" and sub in (
        "create",
        "edit",
        "delete",
        "upload",
        "delete-asset",
    ):
        return _gh_target(p, ctx, cmd_env, f"gh release {sub}")
    if group == "api":
        return _decide_gh_api(p, ctx, cmd_env, stdin)
    return ALLOW


def _hidden_query_evidence(paths: list[str | None], ctx: Ctx) -> str:
    """中身の見えない GraphQL のクエリの手掛かり。

    読めるファイルの中身、コマンドの全文（同じコマンドの中で作ったクエリ）、値の決まらない
    変数の代入の元を合わせる。ここにマージや ref の書き換えの mutation の名前があれば止める。
    """
    parts = [ctx.script_text, *ctx.opaque.values()]
    for path in paths:
        if path and path != "-":
            full = _join(ctx.cwd, path) if not path.startswith("/") else path
            parts.append((ctx.files.get(full) if full else None) or "")
    return "\n".join(parts)


def _json_text_closes_pr(text: str) -> bool:
    """JSON 本文に state=closed が含まれるか。"""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return bool(_JSON_STATE_CLOSED.search(text))
    if isinstance(data, dict):
        state = data.get("state")
        return isinstance(state, str) and state.strip().lower() == "closed"
    return False


def _gh_api_closes_pr(
    p: GhArgs, fields: list[Arg], ctx: Ctx, stdin: Stdin | None
) -> bool:
    """gh api のフィールドや --input に PR クローズ（state=closed）または未解決本文が含まれるか。"""
    stdin_text = stdin.text if stdin is not None else None
    for a in fields:
        key, eq, val = a.value.partition("=")
        if not eq:
            if not a.resolved:
                return True
            continue
        if key.strip().lower() != "state":
            continue
        if not a.resolved:
            return True
        v = val.strip()
        if v.startswith("@"):
            path = v[1:]
            if path == "-":
                if stdin_text is None or stdin_text.strip().lower() == "closed":
                    return True
            else:
                full = _join(ctx.cwd, path) if not path.startswith("/") else path
                content = ctx.files.get(full) if full else None
                if content is None or content.strip().lower() == "closed":
                    return True
        elif v.lower() == "closed":
            return True
    for inp in p.flags.get("--input", []):
        if not inp.resolved:
            return True
        path = inp.value
        if path == "-":
            if stdin_text is None or _json_text_closes_pr(stdin_text):
                return True
            continue
        full = _join(ctx.cwd, path) if not path.startswith("/") else path
        content = ctx.files.get(full) if full else None
        if content is None or _json_text_closes_pr(content):
            return True
    return False


def _decide_gh_api(
    p: GhArgs, ctx: Ctx, cmd_env: dict[str, str], stdin: Stdin | None = None
) -> Verdict:
    if len(p.positional) < 2:
        return ALLOW
    endpoint = p.positional[1]
    method_arg = _gh_flag(p, "-X", "--method")
    fields = [
        a for k in ("-f", "--raw-field", "-F", "--field") for a in p.flags.get(k, [])
    ]
    has_body = bool(fields) or "--input" in p.flags
    if method_arg is None:
        method: str | None = "POST" if has_body else "GET"
    else:
        method = method_arg.value.upper() if method_arg.resolved else None
    pr_close = _gh_api_closes_pr(p, fields, ctx, stdin)
    if not endpoint.resolved:
        if method in _READ_METHODS:
            return ALLOW
        # owner と repo が書いてあれば、番号などが変数でも宛先は決まる
        path = _api_path(endpoint.value.replace(UNKNOWN, "_unknown_"))
        m = re.match(r"^repos/([^/]+)/([^/]+)", path)
        if not m or "_unknown_" in m.group(1) + m.group(2):
            return _deny_unresolved(
                "gh api の書き込み", "エンドポイントが変数やコマンド置換で決まる"
            )
        return _check_rest_write(
            path, method, ctx, cmd_env, "gh api", pr_close=pr_close
        )
    path = _api_path(endpoint.value)
    if path == "graphql":
        query_fields = [a for a in fields if a.value.startswith("query=")]
        hidden: list[str | None] = [a.value for a in p.flags.get("--input", [])]
        texts: list[str] = []
        for q in query_fields:
            text = q.value[len("query=") :]
            if not q.resolved:
                hidden.append(None)
            elif text.startswith("@"):
                hidden.append(text[1:])
            else:
                texts.append(text)
        if hidden or not query_fields:
            texts.append(_hidden_query_evidence(hidden, ctx))
        for text in texts:
            m = _GRAPHQL_WRITES.search(text)
            if m:
                return _deny_unresolved(
                    f"GraphQL の {m.group(1)}", "GraphQL はノード ID で宛先を指す"
                )
        return ALLOW
    if method in _READ_METHODS:
        return ALLOW
    return _check_rest_write(path, method, ctx, cmd_env, "gh api", pr_close=pr_close)


_READ_METHODS = ("GET", "HEAD")


def _api_path(value: str) -> str:
    v = unquote(value.strip())
    v = re.sub(r"^https?://[^/]+?(?:/api/v3)?(?=/|$)", "", v, flags=re.IGNORECASE)
    v = v.split("?", 1)[0].split("#", 1)[0]
    return posixpath.normpath("/" + v).strip("/")


def _api_host(url: str) -> str | None:
    m = re.match(r"^(?:https?://)?(?:[^@/]*@)?([^/:?#]+)", url.strip(), re.IGNORECASE)
    return m.group(1).lower() if m else None


# gh api が置き換えるプレースホルダー（gh 2.105.0 の (\\:(owner|repo|branch)\\b|\\{[a-z]+\\})）
_PLACEHOLDER = re.compile(r"\{[a-z]+\}|:(?:owner|repo|branch)")


def _rest_op(op_name: str, method: str | None) -> str:
    """REST の書き込みの op。パス（入力の値）は写さない。メソッドは決まった名前のときだけ書く。"""
    known = method if method in ("POST", "PUT", "PATCH", "DELETE") else "書き込み"
    return f"{op_name} の {known}"


def _is_rest_write(rest: str, method: str | None, pr_close: bool) -> bool:
    if _REST_WRITE_PATH.match(rest):
        return not (rest == "" and method not in ("PATCH", "DELETE", None))
    return bool(
        pr_close and _REST_PR_PATH.match(rest) and method in ("PATCH", "POST", None)
    )


def _check_rest_write(
    path: str,
    method: str | None,
    ctx: Ctx,
    cmd_env: dict[str, str],
    op_name: str,
    *,
    pr_close: bool = False,
) -> Verdict:
    by_id = re.match(r"^repositories/[^/]+(?:/(.*))?$", path)
    if by_id and _is_rest_write(by_id.group(1) or "", method, pr_close):
        return _deny_unresolved(
            _rest_op(op_name, method),
            "リポジトリを数値の ID で指している",
        )
    m = re.match(r"^repos/([^/]+)/([^/]+)(?:/(.*))?$", path)
    if not m:
        return ALLOW
    owner, repo, rest = m.group(1), m.group(2), m.group(3) or ""
    if not _is_rest_write(rest, method, pr_close):
        return ALLOW
    op = _rest_op(op_name, method)
    if _PLACEHOLDER.fullmatch(owner) or _PLACEHOLDER.fullmatch(repo):
        default = _gh_default(ctx, cmd_env, op)
        if isinstance(default, Verdict):
            return default
        candidates = []
        for d in default:
            d_owner, d_repo = d.split("/", 1)
            o = d_owner if _PLACEHOLDER.fullmatch(owner) else owner.lower()
            r = d_repo if _PLACEHOLDER.fullmatch(repo) else repo.lower()
            candidates.append(f"{o}/{r}")
    elif "\0" in owner or "\0" in repo:
        return _deny_unresolved(op, "owner や repo が変数で決まる")
    else:
        candidates = [f"{owner}/{repo}".lower()]
    for r in candidates:
        e = blocked_entry(r, ctx.blocked)
        if e:
            return _deny(op, r, e)
    return ALLOW


# --- curl / wget -----------------------------------------------------------

_CURL_WITH_VALUE = {
    "-X", "--request", "-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "--json", "-F",
    "--form", "-T", "--upload-file", "-H", "--header", "-o", "--output", "-u", "--user", "-A", "--user-agent",
    "-e", "--referer", "-b", "--cookie", "-c", "--cookie-jar", "-D", "--dump-header", "-K", "--config",
    "--max-time", "-m", "--connect-timeout", "-w", "--write-out", "--url", "--method", "--post-data",
    "--body-data", "--post-file", "--body-file",
}  # fmt: skip


_CURL_SHORT_WITH_VALUE = set("XdFTHouAebcDKmwE")


def _split_short_flags(args: list[Arg]) -> list[Arg]:
    """curl の -sXPUT のようにまとめた短いフラグを、1 つずつに分ける。"""
    out: list[Arg] = []
    for a in args:
        v = a.value
        if not (v.startswith("-") and not v.startswith("--") and len(v) > 2):
            out.append(a)
            continue
        letters = v[1:]
        for j, ch in enumerate(letters):
            out.append(Arg("-" + ch, a.resolved))
            if ch in _CURL_SHORT_WITH_VALUE:
                if letters[j + 1 :]:
                    out.append(Arg(letters[j + 1 :], a.resolved))
                break
    return out


_BODY_FLAGS = {
    "-d",
    "--data",
    "--data-raw",
    "--data-binary",
    "--data-urlencode",
    "--json",
    "-F",
    "--form",
    "--post-data",
    "--body-data",
    "--post-file",
    "--body-file",
}


@dataclass
class HttpRequest:
    """curl や wget の 1 回の転送。"""

    method: str | None = None
    body: list[str] = field(default_factory=list)
    body_items: list[tuple[Arg, bool]] = field(default_factory=list)
    urls: list[Arg] = field(default_factory=list)
    unresolved_body: bool = False
    method_unknown: bool = False  # -X などはあるが、値が変数やコマンド置換で決まる
    explicit_method: bool = False
    get: bool = False  # curl -G／--get


def _parse_http_args(name: str, args: list[Arg]) -> HttpRequest:
    req = HttpRequest()
    positional_method = name in ("http", "https", "xh", "xhs")
    i = 0
    while i < len(args):
        a = args[i]
        v = a.value
        key, eq, val = v.partition("=") if v.startswith("--") else (v, "", "")
        if key in _CURL_WITH_VALUE and (eq or i + 1 < len(args)):
            arg = Arg(val, a.resolved) if eq else args[i + 1]
            i += 1 if eq else 2
            if key in ("-X", "--request", "--method"):
                req.method = arg.value.upper() if arg.resolved else None
                req.method_unknown = not arg.resolved
                req.explicit_method = True
            elif key in _BODY_FLAGS:
                req.body.append(arg.value)
                from_file = arg.value.startswith("@") or key in (
                    "--post-file",
                    "--body-file",
                )
                req.body_items.append((arg, from_file))
                req.unresolved_body |= not arg.resolved or from_file
                req.method = req.method or "POST"
            elif key in ("-T", "--upload-file"):
                req.method = req.method or "PUT"
            elif key == "--url":
                req.urls.append(arg)
            continue
        i += 1
        if v in ("-G", "--get"):
            req.get = True
        if v.startswith("-"):
            continue
        if positional_method and re.fullmatch(r"[A-Za-z]+", v) and not req.urls:
            req.method = v.upper()
        else:
            req.urls.append(a)
    if req.get and not req.explicit_method:
        req.method = "GET"
    return req


def _http_closes_pr(req: HttpRequest, ctx: Ctx, stdin: Stdin | None) -> bool:
    """curl 等の本文に PR クローズ（state=closed）または未解決本文が含まれるか。"""
    stdin_text = stdin.text if stdin is not None else None
    for arg, is_file in req.body_items:
        if not arg.resolved:
            return True
        raw = arg.value
        if is_file:
            path = raw.removeprefix("@")
            if path == "-":
                if stdin_text is None or _json_text_closes_pr(stdin_text):
                    return True
            else:
                full = _join(ctx.cwd, path) if not path.startswith("/") else path
                content = ctx.files.get(full) if full else None
                if content is None or _json_text_closes_pr(content):
                    return True
        elif _json_text_closes_pr(raw):
            return True
    return bool(not req.body_items and req.unresolved_body)


def _decide_http_url(
    name: str, url: str, req: HttpRequest, ctx: Ctx, stdin: Stdin | None = None
) -> Verdict:
    if "git-receive-pack" in url:
        repo = repo_from_url(url.split("/git-receive-pack")[0])
        e = repo and blocked_entry(repo, ctx.blocked)
        return _deny(f"{name} での push", repo, e) if e else ALLOW
    host = _api_host(url)
    if not host or not (
        host.startswith(("api.", "uploads.")) or "/api/" in url.lower()
    ):
        return ALLOW
    path = _api_path(url if "://" in url else "https://" + url)
    if path == "graphql":
        if req.unresolved_body:
            why = "本文が変数やファイルで渡され中身を見られない"
            return _deny_unresolved(f"{name} での GraphQL", why)
        m = _GRAPHQL_WRITES.search("\n".join(req.body))
        if m:
            return _deny_unresolved(
                f"GraphQL の {m.group(1)}", "GraphQL はノード ID で宛先を指す"
            )
        return ALLOW
    pr_close = _http_closes_pr(req, ctx, stdin)
    if req.method_unknown:
        return _check_rest_write(path, None, ctx, {}, name, pr_close=pr_close)
    method = req.method or ("POST" if req.body else "GET")
    if method in _READ_METHODS:
        return ALLOW
    return _check_rest_write(path, method, ctx, {}, name, pr_close=pr_close)


def _decide_http(name: str, args: list[Arg], ctx: Ctx, stdin: Stdin | None) -> Verdict:
    args = _split_short_flags(args)
    nexts = [i for i, a in enumerate(args) if a.value in ("--next", "-:")]
    if nexts:  # curl --next は転送ごとにメソッドと本文を分ける
        bounds = [-1, *nexts, len(args)]
        for lo, hi in itertools.pairwise(bounds):
            v = _decide_http(name, args[lo + 1 : hi], ctx, stdin)
            if not v.allowed:
                return v
        return ALLOW
    req = _parse_http_args(name, args)
    globoff = any(a.value in ("-g", "--globoff") for a in args)
    if stdin is not None and stdin.text:
        req.body.append(stdin.text)
        req.body_items.append((Arg(stdin.text, True), False))
    for u in req.urls:
        if not u.resolved:
            if req.method_unknown or req.method not in (None, *_READ_METHODS):
                return _deny_unresolved(
                    f"{name} の書き込み", "URL が変数やコマンド置換で決まる"
                )
            continue
        writes = (
            req.method_unknown
            or (req.method or ("POST" if req.body else "GET")) not in _READ_METHODS
        )
        if (
            name == "curl"
            and writes
            and not globoff
            and re.search(r"[{}\[\]]", u.value)
        ):
            # curl は URL の {a,b} と [1-3] を展開する。展開した宛先は 1 つずつ追わない
            return _deny_unresolved(f"{name} の書き込み", "URL の glob で宛先が決まる")
        v = _decide_http_url(name, u.value, req, ctx, stdin)
        if not v.allowed:
            return v
    return ALLOW


# --- 秘密露出コマンド遮断 (secret-guard) -----------------------------------

_SECRET_PS_ALT = "pgrep -f <pattern> または ps -p <PID> -o pid=,etime=,stat="
_SECRET_ENV_ALT = 'test -n "${VAR:-}" && echo set（値を出さず存在確認のみ）'
_SECRET_HTTP_ALT = "curl -sS -o /dev/null -w '%{http_code}\\n' <URL>"
_SECRET_LSOF_ALT = "lsof -nP -iTCP:<PORT> -sTCP:LISTEN（対象ポートに限定）"

_SAFE_ENV_VARS = frozenset(
    {"PATH", "HOME", "USER", "SHELL", "PWD", "LANG", "LC_ALL", "TERM", "TMPDIR"}
)
_INFO_FLAGS = frozenset({"--help", "--version"})
_ENV_WITH_VALUE = frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"})
_ENV_SPLIT_UNSUPPORTED = re.compile(r"\\[_cfnrtv#$]|\$\{")
_PROC_SECRET_PATH = re.compile(r"^/proc/[^/\s]+(?:/task/[^/\s]+)?/(?:environ|cmdline)$")
_FILE_READ_TOOLS = frozenset(
    {
        "cat",
        "head",
        "tail",
        "less",
        "more",
        "strings",
        "tr",
        "od",
        "xxd",
        "hexdump",
        "base64",
        "cp",
        "dd",
        "sed",
        "awk",
        "gawk",
        "mawk",
        "nawk",
        "nl",
        "tac",
        "rev",
        "cut",
        "sort",
        "uniq",
        "tee",
    }
)
_GREP_TOOLS = frozenset({"grep", "egrep", "fgrep"})
_SEARCH_TOOLS = _GREP_TOOLS | frozenset({"rg"})
_GREP_WITH_VALUE = frozenset(
    {
        "-e",
        "--regexp",
        "-f",
        "--file",
        "-m",
        "--max-count",
        "-A",
        "--after-context",
        "-B",
        "--before-context",
        "-C",
        "--context",
        "-d",
        "--directories",
        "-D",
        "--devices",
        "--include",
        "--exclude",
        "--exclude-from",
        "--exclude-dir",
        "--label",
        "--binary-files",
    }
)
_GREP_SHORT_VALUE_LETTERS = frozenset("efmABCdD")
_RG_WITH_VALUE = frozenset(
    {
        "-e",
        "--regexp",
        "-f",
        "--file",
        "-m",
        "--max-count",
        "-A",
        "--after-context",
        "-B",
        "--before-context",
        "-C",
        "--context",
        "-g",
        "--glob",
        "--iglob",
        "-t",
        "--type",
        "-T",
        "--type-not",
        "-j",
        "--threads",
        "-d",
        "--max-depth",
        "-E",
        "--encoding",
        "-M",
        "--max-columns",
        "-r",
        "--replace",
    }
)
_RG_SHORT_VALUE_LETTERS = frozenset("efmABCgtTjdEMr")

_PS_WITH_VALUE = frozenset(
    {
        "-p",
        "-u",
        "-U",
        "-g",
        "-G",
        "-t",
        "-s",
        "-C",
        "-n",
        "-q",
        "-o",
        "-O",
        "--pid",
        "--ppid",
        "--user",
        "--User",
        "--group",
        "--Group",
        "--tty",
        "--sid",
        "--format",
        "--sort",
        "--cols",
        "--columns",
        "--lines",
        "--width",
        "--quick-pid",
    }
)
_PS_SHORT_VALUE_LETTERS = frozenset("puUgGtsCnqoO")
_PS_DANGEROUS_COLS = frozenset({"args", "command", "cmd", "cmdline"})
_PS_AIX_DANGEROUS = re.compile(r"(?:^|[^%])(?:%%)*%a")

_PGREP_WITH_VALUE = frozenset(
    {
        "-d",
        "-F",
        "-g",
        "-G",
        "-P",
        "-s",
        "-t",
        "-u",
        "-U",
        "-O",
        "--delimiter",
        "--pidfile",
        "--pgroup",
        "--group",
        "--parent",
        "--session",
        "--terminal",
        "--euid",
        "--uid",
        "--older",
    }
)
_PGREP_SHORT_VALUE_LETTERS = frozenset("dFgGPstuUO")

_CURL_SECRET_FLAGS = frozenset(
    {
        "-v",
        "--verbose",
        "-i",
        "--include",
        "--show-headers",
        "-I",
        "--head",
        "-D",
        "--dump-header",
        "--trace",
        "--trace-ascii",
        "--trace-time",
    }
)
_CURL_WRITE_OUT_SECRET = re.compile(r"(?i)%\{header_json\}|%header\{")

_WGET_SHORT_WITH_VALUE = frozenset("OPtTUoaiBeQ")
_WGET_WITH_VALUE = frozenset(
    {
        "-O",
        "--output-document",
        "-P",
        "--directory-prefix",
        "-t",
        "--tries",
        "-T",
        "--timeout",
        "-U",
        "--user-agent",
        "-o",
        "--output-file",
        "-a",
        "--append-output",
        "-i",
        "--input-file",
        "-B",
        "--base",
        "-e",
        "--execute",
        "-Q",
        "--quota",
        "--header",
        "--method",
        "--post-data",
        "--post-file",
        "--body-data",
        "--body-file",
    }
)
_WGET_SECRET_FLAGS = frozenset(
    {"-d", "--debug", "-S", "--server-response", "--save-headers"}
)


def _deny_secret(what: str, alternative: str) -> Verdict:
    return Verdict(
        False,
        f"secret-guard: {what}を実行前に止めました。プロセス引数・環境変数・HTTP ヘッダに秘密情報が含まれるおそれがあります。\n"
        f"安全な代替: {alternative}",
    )


def _env_is_info_only(args: list[Arg]) -> bool:
    """env 自身のオプション位置（--・NAME=VAL・実行コマンドより前）の --help/--version のみ認識する。"""
    i = 0
    while i < len(args):
        v = args[i].value
        if v == "--" or not v.startswith("-") or v == "-":
            return False
        if v in _INFO_FLAGS:
            return True
        if v in _ENV_WITH_VALUE:
            i += 2
            continue
        i += 1
    return False


def _has_info_flag(rest: list[Arg], extra: frozenset[str] = frozenset()) -> bool:
    info = _INFO_FLAGS | extra
    for a in rest:
        if a.value == "--":
            break
        if a.value in info:
            return True
    return False


def _is_fully_quoted(raw: str) -> bool:
    return len(raw) >= 2 and (
        (raw[0] == "'" and raw[-1] == "'") or (raw[0] == '"' and raw[-1] == '"')
    )


def _proc_glob_matches(norm: str) -> bool:
    if not any(ch in norm for ch in "*?["):
        return False
    parts = [p for p in norm.lstrip("/").split("/") if p]
    if not parts or not fnmatch.fnmatchcase("proc", parts[0]):
        return False
    if "**" in parts:
        return fnmatch.fnmatchcase("environ", parts[-1]) or fnmatch.fnmatchcase(
            "cmdline", parts[-1]
        )
    if len(parts) == 3:
        return fnmatch.fnmatchcase("environ", parts[2]) or fnmatch.fnmatchcase(
            "cmdline", parts[2]
        )
    if len(parts) == 5 and fnmatch.fnmatchcase("task", parts[2]):
        return fnmatch.fnmatchcase("environ", parts[4]) or fnmatch.fnmatchcase(
            "cmdline", parts[4]
        )
    return False


def _is_proc_secret_path(
    path: str, cwd: str | None = None, *, allow_glob: bool = False
) -> bool:
    if not path:
        return False
    candidate = path.removeprefix("if=")
    if not candidate.startswith("/") and cwd:
        candidate = posixpath.join(cwd, candidate)
    norm = re.sub(r"/+", "/", posixpath.normpath(candidate))
    if _PROC_SECRET_PATH.search(norm):
        return True
    if allow_glob and norm.startswith("/"):
        return _proc_glob_matches(norm)
    return False


def _check_shell_var_dump(name: str, rest: list[Arg]) -> Verdict:
    """export / declare / typeset の変数一覧・値表示呼び出しを遮断する（M-1/M-2）。"""
    has_print = False
    positional: list[Arg] = []
    end_opts = False
    for a in rest:
        v = a.value
        if not end_opts and v == "--":
            end_opts = True
            continue
        if not end_opts and (
            (v.startswith("-") and len(v) > 1)
            or (name in ("declare", "typeset") and v.startswith("+") and len(v) > 1)
        ):
            if not v.startswith("--") and "p" in v[1:]:
                has_print = True
            continue
        positional.append(a)
    if has_print or not positional:
        return _deny_secret(f"{name} による環境変数・シェル変数の表示", _SECRET_ENV_ALT)
    return ALLOW


def _check_printenv(rest: list[Arg]) -> Verdict:
    if _has_info_flag(rest):
        return ALLOW
    names: list[Arg] = []
    end_opts = False
    for a in rest:
        v = a.value
        if not end_opts and v == "--":
            end_opts = True
            continue
        if not end_opts and v.startswith("-") and len(v) > 1:
            continue
        names.append(a)
    if not names or any(not a.resolved or a.value not in _SAFE_ENV_VARS for a in names):
        return _deny_secret("printenv による環境変数の表示", _SECRET_ENV_ALT)
    return ALLOW


def _ps_consume_format_opt(
    rem: str, rest: list[Arg], i: int, format_specs: list[Arg]
) -> int:
    if rem:
        format_specs.append(Arg(rem, rest[i].resolved))
        return i + 1
    if i + 1 < len(rest):
        format_specs.append(rest[i + 1])
        return i + 2
    return i + 1


def _ps_parse_cluster(
    cluster: str,
    rest: list[Arg],
    i: int,
    *,
    is_posix: bool,
    format_specs: list[Arg],
    flags: set[str],
) -> int:
    val_letters = _PS_SHORT_VALUE_LETTERS if is_posix else frozenset("ptUG")
    for j, ch in enumerate(cluster):
        if ch in ("o", "O"):
            if ch == "O":
                flags.add("O")
            return _ps_consume_format_opt(cluster[j + 1 :], rest, i, format_specs)
        if ch in val_letters:
            return i + (1 if cluster[j + 1 :] else 2)
        if is_posix and ch in ("e", "A"):
            flags.add("posix_all")
        elif not is_posix and ch == "e":
            flags.add("env")
        elif ch in ("f", "F", "l"):
            flags.add("full")
        elif ch == "w":
            flags.add("wide")
        elif ch in ("a", "u", "x"):
            flags.add("bsd_all_user")
    return i + 1


def _ps_has_dangerous_format(format_specs: list[Arg]) -> bool:
    for spec in format_specs:
        if not spec.resolved:
            return True
        if _PS_AIX_DANGEROUS.search(spec.value):
            return True
        for part in re.split(r"[,\s]+", spec.value.strip()):
            if not part:
                continue
            col = part.split("=", 1)[0].split(":", 1)[0].strip().lower()
            if col in _PS_DANGEROUS_COLS:
                return True
    return False


def _check_ps(rest: list[Arg]) -> Verdict:
    if _has_info_flag(rest, frozenset({"--info", "-V"})):
        return ALLOW
    format_specs: list[Arg] = []
    flags: set[str] = set()
    i = 0
    while i < len(rest):
        v = rest[i].value
        if v == "--":
            break
        if v.startswith("--"):
            key, eq, val = v.partition("=")
            if key == "--format":
                i = _ps_consume_format_opt(val if eq else "", rest, i, format_specs)
            elif key in _PS_WITH_VALUE:
                if key in ("--width", "--cols", "--columns"):
                    flags.add("wide")
                i += 1 if eq else 2
            else:
                if key == "--full":
                    flags.add("full")
                elif key == "--everyone":
                    flags.add("posix_all")
                i += 1
        elif v.startswith("-") and len(v) > 1:
            i = _ps_parse_cluster(
                v[1:], rest, i, is_posix=True, format_specs=format_specs, flags=flags
            )
        elif re.fullmatch(r"[A-Za-z]+", v):
            i = _ps_parse_cluster(
                v, rest, i, is_posix=False, format_specs=format_specs, flags=flags
            )
        else:
            i += 1

    if flags & {"env", "wide", "full", "O", "bsd_all_user"}:
        return _deny_secret("ps によるプロセス引数・環境変数の表示", _SECRET_PS_ALT)
    if not format_specs:
        return _deny_secret("ps による既定列（引数含む）の表示", _SECRET_PS_ALT)
    if _ps_has_dangerous_format(format_specs):
        return _deny_secret("ps によるプロセス引数列の表示", _SECRET_PS_ALT)
    return ALLOW


def _check_pgrep(rest: list[Arg]) -> Verdict:
    if _has_info_flag(rest, frozenset({"-V"})):
        return ALLOW
    has_a = False
    has_l = False
    has_f = False
    i = 0
    while i < len(rest):
        v = rest[i].value
        if v == "--":
            break
        if v.startswith("--"):
            key, eq, _ = v.partition("=")
            if key == "--list-full":
                has_a = True
            elif key == "--list-name":
                has_l = True
            elif key == "--full":
                has_f = True
            elif key in _PGREP_WITH_VALUE and not eq:
                i += 2
                continue
            i += 1
            continue
        if v.startswith("-") and len(v) > 1:
            consumed = False
            for j, ch in enumerate(v[1:]):
                if ch in _PGREP_SHORT_VALUE_LETTERS:
                    i += 1 if v[1 + j + 1 :] else 2
                    consumed = True
                    break
                if ch == "a":
                    has_a = True
                elif ch == "l":
                    has_l = True
                elif ch == "f":
                    has_f = True
            if not consumed:
                i += 1
            continue
        i += 1
    if has_a or (has_l and has_f):
        return _deny_secret("pgrep によるプロセス全引数の表示", _SECRET_PS_ALT)
    return ALLOW


_LSOF_SAFE_NO_VAL = frozenset("nPtwblh?vR")
_LSOF_SAFE_WITH_VAL = frozenset("sF")
_LSOF_SELECTOR_WITH_VAL = frozenset("pucgdD")


def _check_lsof(rest: list[Arg]) -> Verdict:
    """lsof は対象ポートに限定した -i 照会のみ許可し、OR 合成による無制限一覧を遮断する。"""
    if _has_info_flag(rest, frozenset({"-h", "-?", "-v"})):
        return ALLOW
    has_port_filter = False
    has_unbounded_net = False
    has_other_selector = False
    has_and = False
    i = 0
    while i < len(rest):
        v = rest[i].value
        if v == "--":
            if i + 1 < len(rest):
                has_other_selector = True
            break
        if v == "-i":
            if i + 1 < len(rest) and ":" in rest[i + 1].value:
                has_port_filter = True
                i += 2
            else:
                has_unbounded_net = True
                i += 1
            continue
        if v.startswith("-i") and len(v) > 2:
            if ":" in v[2:]:
                has_port_filter = True
            else:
                has_unbounded_net = True
            i += 1
            continue
        if v.startswith("-") and len(v) > 1 and not v.startswith("--"):
            consumed = False
            for j, ch in enumerate(v[1:]):
                if ch == "a":
                    has_and = True
                elif ch in _LSOF_SAFE_NO_VAL:
                    continue
                elif ch in _LSOF_SAFE_WITH_VAL:
                    i += 1 if v[1 + j + 1 :] else 2
                    consumed = True
                    break
                else:
                    has_other_selector = True
                    if ch in _LSOF_SELECTOR_WITH_VAL:
                        i += 1 if v[1 + j + 1 :] else 2
                        consumed = True
                        break
            if not consumed:
                i += 1
            continue
        if v.startswith("+") and len(v) > 1:
            has_other_selector = True
            i += 2 if v in ("+d", "+D") and i + 1 < len(rest) else 1
            continue
        has_other_selector = True
        i += 1
    if not has_port_filter or has_unbounded_net or (has_other_selector and not has_and):
        return _deny_secret("lsof によるオープンファイル一覧の表示", _SECRET_LSOF_ALT)
    return ALLOW


_STDOUT_PATHS = frozenset(
    {
        "-",
        "/dev/stdout",
        "/dev/stderr",
        "/dev/fd/1",
        "/dev/fd/2",
        "/proc/self/fd/1",
        "/proc/self/fd/2",
    }
)


def _curl_write_out_exposes_headers(arg: Arg | None) -> bool:
    if arg is None:
        return False
    if not arg.resolved or arg.value.startswith("@"):
        return True
    return bool(_CURL_WRITE_OUT_SECRET.search(arg.value))


def _curl_cookie_jar_exposes_stdout(arg: Arg | None) -> bool:
    if arg is None:
        return False
    if not arg.resolved:
        return True
    norm = (
        arg.value
        if arg.value == "-"
        else re.sub(r"/+", "/", posixpath.normpath(arg.value))
    )
    return norm in _STDOUT_PATHS


def _check_curl_secret(rest: list[Arg]) -> Verdict:
    i = 0
    while i < len(rest):
        v = rest[i].value
        if v == "--":
            break
        if v.startswith("--"):
            key, eq, val = v.partition("=")
            if key in _CURL_SECRET_FLAGS:
                return _deny_secret(
                    "curl による HTTP ヘッダ・詳細トレースの表示", _SECRET_HTTP_ALT
                )
            if key in ("--write-out", "--cookie-jar"):
                val_arg = (
                    Arg(val, rest[i].resolved)
                    if eq
                    else (rest[i + 1] if i + 1 < len(rest) else None)
                )
                if key == "--write-out" and _curl_write_out_exposes_headers(val_arg):
                    return _deny_secret(
                        "curl --write-out による HTTP ヘッダの表示", _SECRET_HTTP_ALT
                    )
                if key == "--cookie-jar" and _curl_cookie_jar_exposes_stdout(val_arg):
                    return _deny_secret(
                        "curl --cookie-jar による Cookie の標準出力表示",
                        _SECRET_HTTP_ALT,
                    )
            if key in _CURL_WITH_VALUE and not eq:
                i += 2
                continue
            i += 1
            continue
        if v.startswith("-") and len(v) > 1:
            consumed = False
            for j, ch in enumerate(v[1:]):
                if f"-{ch}" in _CURL_SECRET_FLAGS:
                    return _deny_secret(
                        "curl による HTTP ヘッダ・詳細トレースの表示", _SECRET_HTTP_ALT
                    )
                if ch in ("w", "c"):
                    rem = v[1 + j + 1 :]
                    val_arg = (
                        Arg(rem, rest[i].resolved)
                        if rem
                        else (rest[i + 1] if i + 1 < len(rest) else None)
                    )
                    if ch == "w" and _curl_write_out_exposes_headers(val_arg):
                        return _deny_secret(
                            "curl -w による HTTP ヘッダの表示", _SECRET_HTTP_ALT
                        )
                    if ch == "c" and _curl_cookie_jar_exposes_stdout(val_arg):
                        return _deny_secret(
                            "curl -c による Cookie の標準出力表示", _SECRET_HTTP_ALT
                        )
                    i += 1 if rem else 2
                    consumed = True
                    break
                if ch in _CURL_SHORT_WITH_VALUE:
                    i += 1 if v[1 + j + 1 :] else 2
                    consumed = True
                    break
            if not consumed:
                i += 1
            continue
        i += 1
    return ALLOW


def _check_wget_secret(rest: list[Arg]) -> Verdict:
    i = 0
    while i < len(rest):
        v = rest[i].value
        if v == "--":
            break
        if v.startswith("--"):
            key, eq, _ = v.partition("=")
            if key in _WGET_SECRET_FLAGS:
                return _deny_secret(
                    "wget による HTTP ヘッダ・デバッグ情報の表示", _SECRET_HTTP_ALT
                )
            if key in _WGET_WITH_VALUE and not eq:
                i += 2
                continue
            i += 1
            continue
        if v.startswith("-") and len(v) > 1:
            consumed = False
            for j, ch in enumerate(v[1:]):
                if f"-{ch}" in _WGET_SECRET_FLAGS:
                    return _deny_secret(
                        "wget による HTTP ヘッダ・デバッグ情報の表示", _SECRET_HTTP_ALT
                    )
                if ch in _WGET_SHORT_WITH_VALUE:
                    i += 1 if v[1 + j + 1 :] else 2
                    consumed = True
                    break
            if not consumed:
                i += 1
            continue
        i += 1
    return ALLOW


def _check_set_secret(rest: list[Arg]) -> Verdict:
    if not rest:
        return _deny_secret("set による全変数の表示", _SECRET_ENV_ALT)
    return ALLOW


_SECRET_EXPOSURE_HANDLERS: dict[str, Callable[[list[Arg]], Verdict]] = {
    "ps": _check_ps,
    "pgrep": _check_pgrep,
    "lsof": _check_lsof,
    "printenv": _check_printenv,
    "set": _check_set_secret,
    "curl": _check_curl_secret,
    "wget": _check_wget_secret,
}


def _check_search_proc_secret(
    name: str, rest: list[Arg], cwd: str | None = None
) -> Verdict:
    """grep / rg のファイル引数・-f 引数での /proc/*/environ・cmdline 読み取りを遮断する。"""
    with_value = _GREP_WITH_VALUE if name in _GREP_TOOLS else _RG_WITH_VALUE
    short_value = (
        _GREP_SHORT_VALUE_LETTERS if name in _GREP_TOOLS else _RG_SHORT_VALUE_LETTERS
    )
    has_explicit_pattern = False
    positionals: list[Arg] = []
    i = 0
    end_opts = False
    while i < len(rest):
        v = rest[i].value
        if not end_opts and v == "--":
            end_opts = True
            i += 1
            continue
        if not end_opts and v.startswith("--"):
            key, eq, val = v.partition("=")
            if key in ("--regexp", "--file"):
                has_explicit_pattern = True
                target = val if eq else (rest[i + 1].value if i + 1 < len(rest) else "")
                if key == "--file" and _is_proc_secret_path(target, cwd):
                    return _deny_secret(
                        "/proc 経由のプロセス環境変数・引数の読み取り", _SECRET_PS_ALT
                    )
            if key in with_value and not eq:
                i += 2
                continue
            i += 1
            continue
        if not end_opts and v.startswith("-") and len(v) > 1:
            consumed = False
            for j, ch in enumerate(v[1:]):
                if ch in ("e", "f"):
                    has_explicit_pattern = True
                    rem = v[1 + j + 1 :]
                    target = (
                        rem if rem else (rest[i + 1].value if i + 1 < len(rest) else "")
                    )
                    if ch == "f" and _is_proc_secret_path(target, cwd):
                        return _deny_secret(
                            "/proc 経由のプロセス環境変数・引数の読み取り",
                            _SECRET_PS_ALT,
                        )
                    i += 1 if rem else 2
                    consumed = True
                    break
                if ch in short_value:
                    i += 1 if v[1 + j + 1 :] else 2
                    consumed = True
                    break
            if not consumed:
                i += 1
            continue
        positionals.append(rest[i])
        i += 1
    file_args = positionals if has_explicit_pattern else positionals[1:]
    for a in file_args:
        if _is_proc_secret_path(a.value, cwd, allow_glob=True):
            return _deny_secret(
                "/proc 経由のプロセス環境変数・引数の読み取り", _SECRET_PS_ALT
            )
    return ALLOW


def _decide_secret_exposure(
    name: str, rest: list[Arg], cwd: str | None = None, *, args_unknown: bool = False
) -> Verdict:
    """プロセス引数・環境変数・HTTP 認証ヘッダを露出させるコマンドを遮断する。"""
    handler = _SECRET_EXPOSURE_HANDLERS.get(name)
    if handler is not None:
        if args_unknown:
            return _deny_secret(f"動的引数付きの {name} 実行", _SECRET_PS_ALT)
        return handler(rest)
    if name in _SEARCH_TOOLS:
        return _check_search_proc_secret(name, rest, cwd)
    if name in _FILE_READ_TOOLS:
        for a in rest:
            if _is_proc_secret_path(a.value, cwd, allow_glob=True):
                return _deny_secret(
                    "/proc 経由のプロセス環境変数・引数の読み取り",
                    _SECRET_PS_ALT,
                )
    return ALLOW


# ---------------------------------------------------------------------------
# 入口（ここから下だけが外界を読む）
# ---------------------------------------------------------------------------


def load_blocked(environ: Mapping[str, str], home: str) -> tuple[str, ...]:
    """既定の一覧に、環境変数と設定ファイルの分を足す。減らす手段は持たない。"""
    entries = list(DEFAULT_BLOCKED)
    entries += re.split(r"[\s,]+", environ.get(EXTRA_BLOCKED_ENV, ""))
    path = EXTRA_BLOCKED_FILE.replace("~", home, 1)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            entries += [line.split("#", 1)[0] for line in f]
    return normalize_blocked(entries)


def _resolve_gitfile(path: str) -> str | None:
    """gitfile（.git ファイルの `gitdir: ...`）から実際の git ディレクトリを返す。"""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            first = f.readline().strip()
    except OSError:
        return None
    if not first.startswith("gitdir:"):
        return None
    raw = first[len("gitdir:") :].strip()
    if not raw:
        return None
    base = os.path.dirname(os.path.abspath(path))
    resolved = os.path.normpath(raw if os.path.isabs(raw) else os.path.join(base, raw))
    return resolved if os.path.isdir(resolved) else None


def _discover_git_dirs(location: str) -> tuple[str, str] | None:
    """location から (git_dir, common_dir) を辿る。worktree は .git ファイルと commondir を追う。"""
    git_dir: str | None = None
    if location.startswith(GIT_DIR_PREFIX):
        candidate = os.path.abspath(location.removeprefix(GIT_DIR_PREFIX))
        if os.path.isfile(candidate):
            candidate = _resolve_gitfile(candidate) or ""
        if (
            candidate
            and os.path.isdir(candidate)
            and (
                os.path.isfile(os.path.join(candidate, "HEAD"))
                or os.path.isfile(os.path.join(candidate, "config"))
            )
        ):
            git_dir = candidate
    else:
        cur = os.path.abspath(location)
        if not os.path.isdir(cur):
            return None
        while True:
            dotgit = os.path.join(cur, ".git")
            if os.path.isdir(dotgit):
                git_dir = dotgit
                break
            if os.path.isfile(dotgit):
                git_dir = _resolve_gitfile(dotgit)
                if git_dir is None:
                    return None
                break
            if (
                os.path.isfile(os.path.join(cur, "HEAD"))
                and os.path.isfile(os.path.join(cur, "config"))
                and os.path.isdir(os.path.join(cur, "objects"))
            ):
                git_dir = cur
                break
            parent = os.path.dirname(cur)
            if parent == cur:
                return None
            cur = parent
    if git_dir is None:
        return None
    commondir_file = os.path.join(git_dir, "commondir")
    if os.path.isfile(commondir_file):
        try:
            with open(commondir_file, encoding="utf-8", errors="replace") as f:
                raw_common = f.readline().strip()
        except OSError:
            return None
        if not raw_common:
            return None
        common_dir = os.path.normpath(
            raw_common
            if os.path.isabs(raw_common)
            else os.path.join(git_dir, raw_common)
        )
    else:
        common_dir = git_dir
    return git_dir, common_dir


_GIT_CONFIG_ESCAPES = {"n": "\n", "t": "\t", "b": "\b", '"': '"', "\\": "\\"}


def _parse_git_section_header(text: str, i: int) -> tuple[str, str | None, int] | None:
    """text[i] は '['。見出しの (section, subsection, 次の位置) を返す。"""
    n = len(text)
    i += 1
    start = i
    while i < n and (text[i].isalnum() or text[i] == "-"):
        i += 1
    if i == start or i >= n:
        return None
    section = text[start:i].lower()
    if text[i] == "]":
        return section, None, i + 1
    if text[i] == ".":
        sub_start = i + 1
        end = text.find("]", sub_start)
        if end < 0 or "\n" in text[sub_start:end]:
            return None
        return section, text[sub_start:end].lower(), end + 1
    if text[i] not in " \t":
        return None
    while i < n and text[i] in " \t":
        i += 1
    if i >= n or text[i] != '"':
        return None
    i += 1
    sub_chars: list[str] = []
    while i < n:
        ch = text[i]
        if ch == "\n":
            return None
        if ch == '"':
            i += 1
            break
        if ch == "\\":
            if i + 1 >= n or text[i + 1] == "\n":
                return None
            sub_chars.append(text[i + 1])
            i += 2
            continue
        sub_chars.append(ch)
        i += 1
    else:
        return None
    while i < n and text[i] in " \t":
        i += 1
    if i >= n or text[i] != "]":
        return None
    return section, "".join(sub_chars), i + 1


def _parse_git_config_value(text: str, i: int) -> tuple[str, int] | None:
    """'=' の直後から行末（またはコメント）までを git-config の規約で読む。"""
    n = len(text)
    while i < n and text[i] in " \t":
        i += 1
    chars: list[str] = []
    trailing_ws: list[str] = []
    in_quote = False
    while i < n:
        ch = text[i]
        if ch == "\r":
            i += 1
            continue
        if ch == "\n":
            if in_quote:
                return None
            i += 1
            break
        if not in_quote and ch in "#;":
            while i < n and text[i] != "\n":
                i += 1
            break
        if ch == '"':
            if trailing_ws:
                chars.extend(trailing_ws)
                trailing_ws.clear()
            in_quote = not in_quote
            i += 1
            continue
        if ch == "\\":
            if i + 1 >= n:
                return None
            nxt = text[i + 1]
            if nxt == "\r" and i + 2 < n and text[i + 2] == "\n":
                i += 3
                continue
            if nxt == "\n":
                i += 2
                continue
            esc = _GIT_CONFIG_ESCAPES.get(nxt)
            if esc is None:
                return None
            if trailing_ws:
                chars.extend(trailing_ws)
                trailing_ws.clear()
            chars.append(esc)
            i += 2
            continue
        if not in_quote and ch in " \t":
            trailing_ws.append(ch)
            i += 1
            continue
        if trailing_ws:
            chars.extend(trailing_ws)
            trailing_ws.clear()
        chars.append(ch)
        i += 1
    if in_quote:
        return None
    return "".join(chars), i


def _parse_git_config_text(text: str) -> list[tuple[str, str | None, str, str]] | None:
    """git の config ファイルの本文を (section, subsection, key, value) の列に解析する。"""
    text = text.removeprefix("\ufeff")
    entries: list[tuple[str, str | None, str, str]] = []
    section: str | None = None
    subsection: str | None = None
    i = 0
    n = len(text)
    while i < n:
        while i < n and text[i] in " \t\r\n":
            i += 1
        if i >= n:
            break
        if text[i] in "#;":
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
            continue
        if text[i] == "[":
            parsed = _parse_git_section_header(text, i)
            if parsed is None:
                return None
            section, subsection, i = parsed
            continue
        if section is None or not text[i].isalpha():
            return None
        start = i
        while i < n and (text[i].isalnum() or text[i] == "-"):
            i += 1
        key = text[start:i].lower()
        while i < n and text[i] in " \t":
            i += 1
        if i >= n or text[i] in "\r\n#;":
            entries.append((section, subsection, key, "true"))
            if i < n and text[i] in "#;":
                j = text.find("\n", i)
                i = n if j < 0 else j + 1
            continue
        if text[i] != "=":
            return None
        val_parsed = _parse_git_config_value(text, i + 1)
        if val_parsed is None:
            return None
        value, i = val_parsed
        entries.append((section, subsection, key, value))
    return entries


@dataclass
class _GitConfigCtx:
    home: str
    git_dir: str
    branch: str | None
    known_remote_urls: set[str] = field(default_factory=set)


def _git_glob_match(pattern: str, text: str, *, ignore_case: bool = False) -> bool:
    """Git の wildmatch 相当（** / * / ? / [...]）で文字列に一致するかを返す。"""
    parts: list[str] = ["^"]
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if pattern.startswith("**/", i):
            parts.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            parts.append(".*")
            i += 2
        elif ch == "*":
            parts.append("[^/]*")
            i += 1
        elif ch == "?":
            parts.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pattern[j] in "!^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                parts.append(re.escape(ch))
                i += 1
            else:
                inner = pattern[i + 1 : j]
                if inner.startswith("!"):
                    inner = "^" + inner[1:]
                parts.append("[" + inner + "]")
                i = j + 1
        else:
            parts.append(re.escape(ch))
            i += 1
    parts.append("$")
    flags = re.IGNORECASE if ignore_case else 0
    return bool(re.match("".join(parts), text, flags))


def _include_if_matches(condition: str, base_dir: str, ctx: _GitConfigCtx) -> bool:
    """includeIf の条件（onbranch / gitdir / gitdir/i / hasconfig:remote.*.url）を評価する。"""
    if condition.startswith("onbranch:"):
        if ctx.branch is None:
            return False
        pat = condition[len("onbranch:") :]
        if pat.endswith("/"):
            pat += "**"
        return _git_glob_match(pat, ctx.branch)
    if condition.startswith(("gitdir:", "gitdir/i:")):
        ignore_case = condition.startswith("gitdir/i:")
        prefix = "gitdir/i:" if ignore_case else "gitdir:"
        pat = condition[len(prefix) :]
        if pat.startswith("~/"):
            pat = os.path.join(ctx.home, pat[2:])
        elif pat.startswith("./"):
            pat = os.path.join(base_dir, pat[2:])
        elif not pat.startswith(("/", "**/")):
            pat = "**/" + pat
        if pat.endswith("/"):
            pat += "**"
        candidates = {os.path.abspath(ctx.git_dir), os.path.realpath(ctx.git_dir)}
        return any(
            _git_glob_match(pat, cand, ignore_case=ignore_case) for cand in candidates
        )
    if condition.startswith("hasconfig:remote.*.url:"):
        pat = condition[len("hasconfig:remote.*.url:") :]
        return any(_git_glob_match(pat, u) for u in ctx.known_remote_urls)
    return False


def _load_git_config_file(
    path: str, ctx: _GitConfigCtx, *, required: bool, depth: int = 0
) -> list[tuple[str, str | None, str, str]] | None:
    if depth > 10:
        return None if required else []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return None if required else []
    entries = _parse_git_config_text(text)
    if entries is None:
        return None if required else []
    out: list[tuple[str, str | None, str, str]] = []
    base_dir = os.path.dirname(os.path.abspath(path))
    for entry in entries:
        out.append(entry)
        sec, sub, key, val = entry
        if sec == "remote" and sub is not None and key == "url" and val:
            ctx.known_remote_urls.add(val)
        should_include = (
            sec == "include" and sub is None and key == "path" and bool(val)
        ) or (
            sec == "includeif"
            and sub is not None
            and key == "path"
            and bool(val)
            and _include_if_matches(sub, base_dir, ctx)
        )
        if should_include:
            inc = val
            if inc.startswith("~/"):
                inc = os.path.join(ctx.home, inc[2:])
            elif not os.path.isabs(inc):
                inc = os.path.join(base_dir, inc)
            included = _load_git_config_file(inc, ctx, required=False, depth=depth + 1)
            if included:
                out.extend(included)
    return out


def _rewrite_git_url(url: str, rules: list[tuple[str, str]]) -> tuple[str, bool]:
    """url.<base>.insteadOf / pushInsteadOf の最長一致で URL を書き換える（空文字も候補に含める）。"""
    best_len = -1
    best_base: str | None = None
    for prefix, base in rules:
        if url.startswith(prefix) and len(prefix) > best_len:
            best_len = len(prefix)
            best_base = base
    if best_base is None:
        return url, False
    return best_base + url[best_len:], True


def _git_env_bool(value: str | None) -> bool:
    return value is not None and value.strip().lower() in ("1", "true", "yes", "on")


def _read_system_git_config(
    env: Mapping[str, str], ctx: _GitConfigCtx
) -> list[tuple[str, str | None, str, str]]:
    if _git_env_bool(env.get("GIT_CONFIG_NOSYSTEM")):
        return []
    if "GIT_CONFIG_SYSTEM" in env:
        system_path = env["GIT_CONFIG_SYSTEM"]
        if not system_path or system_path == os.devnull:
            return []
        return _load_git_config_file(system_path, ctx, required=False) or []
    return _load_git_config_file("/etc/gitconfig", ctx, required=False) or []


def _read_global_git_config(
    env: Mapping[str, str], ctx: _GitConfigCtx
) -> list[tuple[str, str | None, str, str]]:
    if "GIT_CONFIG_GLOBAL" in env:
        global_path = env["GIT_CONFIG_GLOBAL"]
        if not global_path or global_path == os.devnull:
            return []
        return _load_git_config_file(global_path, ctx, required=False) or []
    xdg = env.get("XDG_CONFIG_HOME") or os.path.join(ctx.home, ".config")
    out: list[tuple[str, str | None, str, str]] = []
    for path in (
        os.path.join(xdg, "git", "config"),
        os.path.join(ctx.home, ".gitconfig"),
    ):
        out.extend(_load_git_config_file(path, ctx, required=False) or [])
    return out


def _read_head_branch(git_dir: str) -> str | None:
    with contextlib.suppress(OSError):
        with open(
            os.path.join(git_dir, "HEAD"), encoding="utf-8", errors="replace"
        ) as f:
            head = f.readline().strip()
        if head.startswith("ref: refs/heads/"):
            return head[len("ref: refs/heads/") :]
    return None


def _resolve_remotes(
    remote_names: list[str],
    remote_urls: Mapping[str, list[str]],
    remote_pushurls: Mapping[str, list[str]],
    gh_resolved: Mapping[str, str],
    instead_of: list[tuple[str, str]],
    push_instead_of: list[tuple[str, str]],
) -> dict[str, Remote]:
    remotes: dict[str, Remote] = {}
    for name in remote_names:
        raw_urls = remote_urls[name]
        raw_pushurls = remote_pushurls[name]
        fetch_urls = tuple(_rewrite_git_url(u, instead_of)[0] for u in raw_urls)
        if raw_pushurls:
            push_urls = tuple(_rewrite_git_url(u, instead_of)[0] for u in raw_pushurls)
        else:
            rewritten_push: list[str] = []
            for u in raw_urls:
                rewritten, matched = _rewrite_git_url(u, push_instead_of)
                rewritten_push.append(
                    rewritten if matched else _rewrite_git_url(u, instead_of)[0]
                )
            push_urls = tuple(rewritten_push)
        readable = bool(fetch_urls or push_urls)
        remotes[name] = Remote(fetch_urls, push_urls, gh_resolved.get(name), readable)
    return remotes


def _build_repo_info(
    entries: list[tuple[str, str | None, str, str]], branch: str | None
) -> RepoInfo:
    remote_names: list[str] = []
    remote_urls: dict[str, list[str]] = {}
    remote_pushurls: dict[str, list[str]] = {}
    gh_resolved: dict[str, str] = {}
    aliases: dict[str, str] = {}
    instead_of: list[tuple[str, str]] = []
    push_instead_of: list[tuple[str, str]] = []
    push_default: str | None = None
    branch_push_remote: dict[str, str] = {}
    branch_remote: dict[str, str] = {}
    for sec, sub, key, val in entries:
        if sec == "alias" and sub is None:
            aliases[key] = val
        elif sec == "url" and sub is not None:
            if key == "insteadof":
                instead_of.append((val, sub))
            elif key == "pushinsteadof":
                push_instead_of.append((val, sub))
        elif sec == "remote" and sub is None and key == "pushdefault":
            push_default = val
        elif sec == "remote" and sub is not None:
            if sub not in remote_urls:
                remote_names.append(sub)
                remote_urls[sub] = []
                remote_pushurls[sub] = []
            if key == "url" and val:
                remote_urls[sub].append(val)
            elif key == "pushurl" and val:
                remote_pushurls[sub].append(val)
            elif key == "gh-resolved":
                gh_resolved[sub] = val
        elif sec == "branch" and sub is not None:
            if key == "pushremote":
                branch_push_remote[sub] = val
            elif key == "remote":
                branch_remote[sub] = val
    remotes = _resolve_remotes(
        remote_names,
        remote_urls,
        remote_pushurls,
        gh_resolved,
        instead_of,
        push_instead_of,
    )
    default = (
        (branch_push_remote.get(branch) if branch else None)
        or push_default
        or (branch_remote.get(branch) if branch else None)
    )
    if default is None and "origin" in remotes:
        default = "origin"
    if default is None and len(remotes) == 1:
        default = next(iter(remotes))
    return RepoInfo(remotes=remotes, default_push_remote=default, git_aliases=aliases)


def _read_all_git_configs(
    env: Mapping[str, str],
    git_dir: str,
    common_dir: str,
    cfg_ctx: _GitConfigCtx,
) -> list[tuple[str, str | None, str, str]] | None:
    """system → global → repo → config.worktree の順に設定を読む。"""
    entries = _read_system_git_config(env, cfg_ctx) + _read_global_git_config(
        env, cfg_ctx
    )
    config_path = os.path.join(common_dir, "config")
    repo_entries = _load_git_config_file(config_path, cfg_ctx, required=True)
    if repo_entries is None:
        return None
    entries.extend(repo_entries)
    worktree_config_enabled = False
    for sec, sub, key, val in repo_entries:
        if sec == "extensions" and sub is None and key == "worktreeconfig":
            worktree_config_enabled = val.lower() in ("true", "yes", "on", "1")
    worktree_config = os.path.join(git_dir, "config.worktree")
    if worktree_config_enabled and os.path.isfile(worktree_config):
        wt_entries = _load_git_config_file(worktree_config, cfg_ctx, required=True)
        if wt_entries is None:
            return None
        entries.extend(wt_entries)
    return entries


def read_repo_info(
    location: str, environ: Mapping[str, str] | None = None
) -> RepoInfo | None:
    """リポジトリの .git/config（worktree は commondir 先）を直接読む。GIT_CONFIG_* には頼らない。"""
    dirs = _discover_git_dirs(location)
    if dirs is None:
        return None
    git_dir, common_dir = dirs
    env = os.environ if environ is None else environ
    home = env.get("HOME", os.path.expanduser("~"))
    branch = _read_head_branch(git_dir)
    # hasconfig:remote.*.url 向けに、全スコープ（system/global/repo/worktree）から先に URL を集める
    seed_ctx = _GitConfigCtx(home=home, git_dir=git_dir, branch=branch)
    if _read_all_git_configs(env, git_dir, common_dir, seed_ctx) is None:
        return None
    cfg_ctx = _GitConfigCtx(
        home=home,
        git_dir=git_dir,
        branch=branch,
        known_remote_urls=set(seed_ctx.known_remote_urls),
    )
    entries = _read_all_git_configs(env, git_dir, common_dir, cfg_ctx)
    if entries is None:
        return None
    return _build_repo_info(entries, branch)


class LazyFiles(Mapping):
    """GraphQL のクエリのファイルを、頼まれたときだけ読む（1 MB まで）。"""

    def __init__(self) -> None:
        self._cache: dict[str, str | None] = {}

    def __getitem__(self, key: str) -> str | None:
        if key not in self._cache:
            try:
                with open(key, encoding="utf-8", errors="replace") as f:
                    self._cache[key] = f.read(1 << 20)
            except OSError:
                self._cache[key] = None
        return self._cache[key]

    def __iter__(self):
        return iter(self._cache)

    def __len__(self) -> int:
        return len(self._cache)


class LazyRepos(Mapping):
    def __init__(self, reader: Callable[[str], RepoInfo | None] = read_repo_info):
        self._reader = reader
        self._cache: dict[str, RepoInfo | None] = {}

    def __getitem__(self, key: str) -> RepoInfo | None:
        if key not in self._cache:
            self._cache[key] = self._reader(key)
        return self._cache[key]

    def __iter__(self):
        return iter(self._cache)

    def __len__(self) -> int:
        return len(self._cache)


# ---------------------------------------------------------------------------
# 判定に使う場所（入力に cwd が無い Cursor の呼び出しでは、作業ツリーから推定する）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Where:
    cwd: str | None  # 確かな作業ディレクトリ（絶対パス）。無ければ None
    source: str  # "payload" | "tool_input" | "estimated" | "none"
    hints: tuple[str, ...] = ()  # 推定の候補。cwd が None のときだけ使う


NOWHERE = Where(None, "none")

ESTIMATE_NOTE = (
    "作業ディレクトリが入力に無かったので、Cursor の作業ツリーから推定して判定しました。"
    "別の場所で実行するなら、Shell の working_directory にその場所の絶対パスを渡してください。"
)


def locate(
    payload: Mapping[str, object],
    environ: Mapping[str, str],
    is_dir: Callable[[str], bool],
    real: Callable[[str], str],
) -> Where:
    """フックの入力から、判定に使う場所を決める。

    入力の cwd と tool_input.cwd（Cursor の working_directory）は、絶対パスのときだけ確かな cwd にする。
    相対パスは、フックのプロセスの場所（Cursor では ~/.claude）からではなく、推定の候補から解く。
    推定の候補は workspace_roots の先頭と CURSOR_PROJECT_DIR だけ。CLAUDE_PROJECT_DIR は
    セッションを始めた場所のまま動かないので使わない。
    """
    tool_input = payload.get("tool_input")
    given = (
        ("payload", payload.get("cwd")),
        (
            "tool_input",
            tool_input.get("cwd") if isinstance(tool_input, Mapping) else None,
        ),
    )
    named = [(src, c) for src, c in given if isinstance(c, str) and c]
    for src, c in named:
        if c.startswith("/"):
            return Where(c, src)
    roots = payload.get("workspace_roots")
    # 2 つ目からは「フックの設定を持つリポジトリ」の場所で、シェルの起動する場所ではない
    raw = [roots[0] if isinstance(roots, list) and roots else None]
    raw.append(environ.get("CURSOR_PROJECT_DIR"))
    bases: list[str] = []
    seen: set[str] = set()
    for c in raw:
        if not (isinstance(c, str) and c.startswith("/") and is_dir(c)):
            continue
        key = real(c)  # symlink でずれた同じ場所は 1 つにまとめる。判定は論理パスのまま
        if key not in seen:
            seen.add(key)
            bases.append(c)
    relative = named[0][1] if named else None
    hints = tuple(_join(b, relative) if relative else b for b in bases)
    return Where(None, "estimated", hints) if hints else NOWHERE


def _decided_deny(verdict: Verdict | None) -> bool:
    return verdict is not None and not verdict.allowed and not verdict.unresolved


def decide_located(
    command: str,
    where: Where,
    env: Mapping[str, str],
    blocked: tuple[str, ...],
    repos: Mapping[str, RepoInfo | None],
    files: Mapping[str, str | None] | None = None,
) -> Verdict:
    """decide() に、推定した場所を足す。推定が無ければ拒否になる入力は、推定の値が何でも拒否のまま。

    推定の場所から取るのは、宛先が決まった拒否と許可だけ。推定の場所での「決められない」は使わない
    （takt の作業ツリーは upstream に禁止の語を持つので、語の規則で宛先と関係なく止まる）。
    """
    if where.cwd is not None:
        return decide(command, where.cwd, env, blocked, repos, files)
    v0 = decide(command, None, env, blocked, repos, files)
    if not v0.allowed:
        return v0  # 推定と関係なく決まった拒否。推定の一文は付けない
    located: list[Verdict | None] = []
    for hint in where.hints:
        try:
            located.append(decide(command, hint, env, blocked, repos, files))
        except Exception:  # noqa: BLE001  候補の失敗は、その候補から拒否も許可も取らない
            located.append(None)
    for verdict in located:
        if _decided_deny(verdict):
            return replace(
                verdict, reason=f"{verdict.reason}\n{ESTIMATE_NOTE}", estimated=True
            )
    if (
        v0.kind == "warn"
        and located
        and all(v is not None and v.kind == "allow" for v in located)
    ):
        return Verdict(
            True,
            f"{v0.unresolved}。Cursor の作業ツリーから推定した場所では宛先が禁止の宛先でないので、通します。",
            estimated=True,
        )
    return v0


def _fallback(command: str) -> Verdict:
    ctx = Ctx(cwd=None, env={}, vars={}, blocked=DEFAULT_BLOCKED, repos={})
    return _unparsed(command, ctx, "判定の途中で失敗した")


def check(command: str, where: Where, environ: Mapping[str, str]) -> Verdict:
    home = environ.get("HOME", os.path.expanduser("~"))
    try:
        blocked = load_blocked(environ, home)
    except Exception:  # noqa: BLE001  追加の一覧を読めなくても、既定の一覧で判定する
        blocked = DEFAULT_BLOCKED
    try:
        repos = LazyRepos(lambda loc: read_repo_info(loc, environ))
        return decide_located(command, where, environ, blocked, repos, LazyFiles())
    except Exception:  # noqa: BLE001  判定の失敗でマージと push を通さない
        return settle(_fallback(command), command, blocked)


def _log_head(command: str) -> str:
    """記録に残すコマンドの先頭の語。前置きの代入を除き、実行ファイルの名前に見える語のときだけ残す。"""
    try:
        tokens = tokenize(command)
    except ParseError:
        return ""
    for tok in tokens:
        if not isinstance(tok, Word):
            continue
        if _ASSIGN.match(tok.raw):
            continue  # GH_TOKEN=… や KEY='a b' の値を残さない
        value = "".join(t for k, t in tok.parts if k == "lit")
        return value[:60] if re.fullmatch(r"[A-Za-z0-9._/+-]+", value) else ""
    return ""


_SECRET_PATTERNS = (
    # URL の資格情報（//user:token@）。ほかの置換が区切りの @ を消す前に、最初に伏せる
    # @ が 2 つ以上あっても、/・?・#・空白を越えない範囲で最後の @ まで伏せる
    (re.compile(r"(//)[^/?#\s]+@"), r"\1***@"),
    # ヘッダの値（Authorization・Proxy-Authorization・Cookie・Set-Cookie）は、行の終わりまで伏せる
    (
        re.compile(r"(?i)\b((?:proxy-)?authorization|(?:set-)?cookie)\s*[:=]\s*[^\n]*"),
        r"\1: ***",
    ),
    # 認証の方式に続く値
    (re.compile(r"(?i)\b(bearer|basic|token)\s+[A-Za-z0-9._~+/=-]+"), r"\1 ***"),
    # GitHub のトークンの形
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{8,}|github_pat_[A-Za-z0-9_]{8,})"), "***"),
    # token=…、password=… などの値
    (
        re.compile(
            r"(?i)\b(token|password|passwd|secret|api[_-]?key)="
            r"(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s&;'\"]+|[\"'][^\s&;]*)"
        ),
        r"\1=***",
    ),
)


def _redact(text: str) -> str:
    """記録とモデルへの理由から、秘密に見える値を伏せる。"""
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


LOG_MAX_BYTES = (
    1 << 20
)  # 記録のファイルの上限（1 MiB）。超えたら .1 に移し、古い .1 は捨てる


def _append_private(path: str, line: str) -> None:
    """本人だけが読める形（置き場 0700、ファイル 0600）で 1 行を追記する。大きさの上限で古い分を切る。

    大きさの確認、.1 への移動、追記は、ロックのファイルで直列にする（同時に動くフックが
    2 回移して、古い履歴を消さないように）。
    """
    import fcntl

    state = os.path.dirname(path)
    os.makedirs(state, mode=0o700, exist_ok=True)
    os.chmod(state, 0o700)
    lock_fd = os.open(path + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        if os.path.exists(path) and os.path.getsize(path) > LOG_MAX_BYTES:
            os.replace(path, path + ".1")
            os.chmod(path + ".1", 0o600)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            os.chmod(path, 0o600)  # すでに在るファイルが 0644 でも直す
            f.write(line)
    finally:
        os.close(lock_fd)  # 閉じるとロックも外れる


def _log_verdict(
    verdict: Verdict, command: str, where: Where, environ: Mapping[str, str]
) -> None:
    """警告と拒否と、推定で決まった許可を 1 行 1 件で追記する。コマンドの全文は残さない（本文に秘密が入りうる）。"""
    import time

    if verdict.kind == "allow" and not verdict.estimated:
        return
    state = environ.get("UPSTREAM_GUARD_STATE") or os.path.join(
        environ.get("HOME", os.path.expanduser("~")),
        ".local",
        "state",
        "upstream-guard",
    )
    head = _log_head(command)
    looks = (
        "merge"
        if re.search(r"merge|マージ", verdict.unresolved or verdict.reason)
        else "push"
    )
    if not re.search(
        r"merge|マージ|push|ref|書き込み|GraphQL", verdict.unresolved or verdict.reason
    ):
        looks = "other"
    record = {
        "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "session": environ.get("ORCA_AGENT_SESSION_ID", ""),
        "cwd": where.cwd or "",
        # 判定を決めた場所の出どころ。候補があっても、推定なしの判定で決まったものは none
        "cwd_source": "estimated"
        if verdict.estimated
        else ("none" if where.cwd is None else where.source),
        "verdict": verdict.kind,
        "reason": _redact(verdict.unresolved or verdict.reason.splitlines()[0])[:300],
        "head": head,
        "length": len(command),
        "looks_like": looks,
    }
    if where.hints:  # 推定の候補（cwd が空のとき、どこで判定したか）
        record["hints"] = list(where.hints)
    name = {"allow": "allows.log", "warn": "warnings.log"}.get(
        verdict.kind, "denials.log"
    )
    with contextlib.suppress(OSError):
        _append_private(
            os.path.join(state, name), json.dumps(record, ensure_ascii=False) + "\n"
        )


def _warning_output(text: str) -> str:
    return json.dumps(
        {
            "systemMessage": text,
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": text,
            },
        },
        ensure_ascii=False,
    )


def hook_main(stdin: str, environ: Mapping[str, str]) -> tuple[int, str]:
    """PreToolUse の入口。(終了コード, 出力) を返す。

    0 で許可（警告のときは出力が stdout へ出す JSON）、2 で拒否（出力は stderr へ出す理由）。
    """
    if not environ.get("ORCA_AGENT_SESSION_ID"):
        return 0, ""  # オーナーの対話のセッションでは何もしない
    try:
        payload = json.loads(stdin)
    except ValueError:
        return 0, ""
    # Bash と Monitor（Claude）、Bash（Codex）。シェルのコマンドを持つものはすべて見る
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return 0, ""
    try:
        where = locate(payload, environ, os.path.isdir, os.path.realpath)
    except Exception:  # noqa: BLE001  場所を決められなければ、推定なしで判定する
        where = NOWHERE
    verdict = check(command, where, environ)
    _log_verdict(verdict, command, where, environ)
    if verdict.kind == "warn":
        return 0, _warning_output(_redact(verdict.warning))
    if verdict.allowed:
        return 0, ""
    return 2, _redact(verdict.reason)


# ---------------------------------------------------------------------------
# 設置と取り外し（~/.claude/settings.json と ~/.codex/hooks.json に 1 項目ずつ）
# ---------------------------------------------------------------------------

HOOK_BIN = "$HOME/.local/bin/upstream-guard"
_MISSING_WARNING = (
    "upstream-guard（警告）: 実行ファイルが無いため、このコマンドのマージと push の判定をしていません。"
    "コマンドは止めていません。副元帥へ知らせてください。"
)
_FAILED_WARNING = (
    "upstream-guard（警告）: 判定が終了コード %s で失敗したため、このコマンドのマージと push の判定をしていません。"
    "コマンドは止めていません。副元帥へ知らせてください。"
)


def _warning_json(text: str) -> str:
    return json.dumps(
        {
            "systemMessage": text,
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": text,
            },
        },
        ensure_ascii=False,
    )


# オーナーの対話のセッションでは Python を起動せずに終える。実行ファイルが無い（リンク切れ、GC、
# make apply の途中）ときと、0（許可）と 2（拒否）以外で終わったときは、コマンドを止めずに、
# それぞれ別の警告を渡す。同じ行を scripts/upstream-guard-hook.sh に置き、ShellCheck を通す。
HOOK_COMMAND = (
    f'G="{HOOK_BIN}"; [ -z "${{ORCA_AGENT_SESSION_ID-}}" ] && exit 0; '
    'if [ -x "$G" ]; then "$G" hook; c=$?; case $c in 0|2) exit $c;; esac; '
    f'printf \'{_warning_json(_FAILED_WARNING)}\\n\' "$c" "$c"; exit 0; fi; '
    f"printf '%s\\n' '{_warning_json(_MISSING_WARNING)}'"
)
HOOK_TIMEOUT = 10
TOML_MARK = "# upstream-guard: managed block"


CLAUDE_MATCHER = "Bash|Monitor"  # Monitor もシェルのコマンドを走らせる
CODEX_MATCHER = "Bash"


def _hook_group(matcher: str) -> dict:
    return {
        "matcher": matcher,
        "hooks": [
            {"type": "command", "command": HOOK_COMMAND, "timeout": HOOK_TIMEOUT}
        ],
    }


def _is_our_handler(handler: dict) -> bool:
    # 前の版の形（実行ファイルを直接呼ぶもの）も自分の項目として扱う
    return ".local/bin/upstream-guard" in handler.get("command", "")


def set_pre_tool_use(
    doc: dict, present: bool, matcher: str
) -> tuple[dict, int | None, list[int]]:
    """PreToolUse の自分のフックを入れ直す・外す。(doc, 自分の位置, 消したグループの元の位置) を返す。

    自分だけのグループが既にあれば、同じ位置で置き換える（並びを変えず、後ろのフックの信頼のキーを
    ずらさない）。ほかのフックと同じグループにある自分のフックは外し、空になったグループだけ消す。
    """
    hooks = doc.setdefault("hooks", {})
    groups: list[dict] = []
    index: int | None = None
    removed: list[int] = []
    for position, group in enumerate(hooks.get("PreToolUse", [])):
        handlers = group.get("hooks", [])
        kept = [h for h in handlers if not _is_our_handler(h)]
        if len(kept) == len(handlers):
            groups.append(group)
        elif kept:
            groups.append({**group, "hooks": kept})
        elif present and index is None:
            index = len(groups)
            groups.append(_hook_group(matcher))
        else:
            removed.append(position)
    if present and index is None:
        index = len(groups)
        groups.append(_hook_group(matcher))
    if groups:
        hooks["PreToolUse"] = groups
    else:
        hooks.pop("PreToolUse", None)
    return doc, index, removed


_TOML_HEADER = re.compile(r"^\s*\[\s*([^\[\]]+?)\s*\]\s*(?:#.*)?$")


def shift_trust_keys(config_text: str, real: str, removed: list[int]) -> str:
    """消したグループより後ろの PreToolUse の信頼のキーを、消した数だけ前へずらす。"""
    if not removed:
        return config_text
    prefix = json.dumps(f"{real}:pre_tool_use:", ensure_ascii=False)[:-1]
    pattern = re.compile(
        r"^(\s*\[\s*hooks\.state\." + re.escape(prefix) + r")(\d+)(:\d+\"\s*\].*)$"
    )
    out = []
    for line in config_text.split("\n"):
        m = pattern.match(line)
        if m:
            g = int(m.group(2))
            line = f"{m.group(1)}{g - sum(1 for r in removed if r < g)}{m.group(3)}"
        out.append(line)
    return "\n".join(out)


def codex_trusted_hash(group: dict) -> str:
    """Codex の hooks.state の trusted_hash（Orca の hook-trust-promotion と同じ算出）。"""
    import hashlib

    h = group["hooks"][0]
    handler = {
        "type": "command",
        "command": h["command"],
        "timeout": h.get("timeout", 600),
        "async": False,
    }
    node = {
        "event_name": "pre_tool_use",
        "hooks": [handler],
        "matcher": group["matcher"],
    }
    text = json.dumps(node, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def _drop_toml_table(text: str, header: str) -> str:
    """見出しが header の表（次の見出しの手前まで）を消す。前の版が印なしで書いた同じキーを重ねないため。"""
    out: list[str] = []
    skipping = False
    for line in text.split("\n"):
        m = _TOML_HEADER.match(line)
        if m or line.strip().startswith("["):
            skipping = bool(m) and m.group(1) == header
            if skipping:
                while out and out[-1] == "":
                    out.pop()
                continue
        if not skipping:
            out.append(line)
    return "\n".join(out).rstrip("\n") + "\n"


def set_codex_trust(config_text: str, key: str | None, trusted_hash: str | None) -> str:
    """config.toml から自分の区画（印の行と続く 3 行）を除き、key があれば末尾に足す。"""
    lines = config_text.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        if lines[i] == TOML_MARK:
            if out and out[-1] == "":
                out.pop()
            i += 4
            continue
        out.append(lines[i])
        i += 1
    text = "\n".join(out).rstrip("\n") + "\n"
    if key is not None:
        text = _drop_toml_table(
            text, f"hooks.state.{json.dumps(key, ensure_ascii=False)}"
        )
        # キーは TOML の基本文字列。JSON の文字列の書き方で \\ と " を逃がす
        quoted = json.dumps(key, ensure_ascii=False)
        text += f'\n{TOML_MARK}\n[hooks.state.{quoted}]\nenabled = true\ntrusted_hash = "{trusted_hash}"\n'
    return text


def _read(path: str, default: str) -> str:
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return f.read()


def _replace_file(path: str, text: str) -> None:
    """一時ファイルに書き終えてから rename で置き換える。途中で失敗しても元のファイルは壊れない。"""
    tmp = f"{path}.tmp-upstream-guard"
    mode = stat.S_IMODE(os.stat(path).st_mode) if os.path.exists(path) else 0o600
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            os.chmod(tmp, mode)  # 中身を書く前に、元のファイルと同じ権限にする
            f.write(text)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


def _write_all(plan: list[tuple[str, str]], stamp: str) -> list[str]:
    """計画したファイルを全部書く。途中で失敗したら、書いた分を元に戻して例外を上げる。"""
    originals: list[tuple[str, str | None]] = []
    try:
        for path, new_text in plan:
            old = _read(path, "") if os.path.exists(path) else None
            if old == new_text:
                continue
            if old is not None:
                backup = f"{path}.bak-upstream-guard-{stamp}"
                with open(backup, "w", encoding="utf-8") as f:
                    os.chmod(backup, 0o600)  # 写しは本人だけが読める
                    f.write(old)
            originals.append((path, old))  # 書く前に登録する
            _replace_file(path, new_text)
    except OSError as e:
        failed_restore = []
        for path, old in reversed(originals):
            try:
                if old is None:
                    if os.path.exists(path):
                        os.remove(path)
                elif _read(path, "") != old:
                    _replace_file(path, old)
            except OSError:
                failed_restore.append(path)
        if failed_restore:
            # 戻せなかったファイルは食い違ったまま。写しの場所を添えて知らせる
            note = ", ".join(
                f"{p}（写し {p}.bak-upstream-guard-{stamp}）" for p in failed_restore
            )
            raise OSError(f"{e}。元に戻せなかった: {note}") from e
        raise
    return [path for path, _ in originals]


@dataclass
class InstallResult:
    written: list[str]
    skipped: list[str]  # 登録できなかった対象と理由


def _ensure_toml(text: str, path: str) -> None:
    """書き換えた config.toml を読めなければ、書かずに失敗させる（壊れた設定を残さない）。"""
    import tomllib

    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(
            f"{path} を書き換えた結果を TOML として読めないので、書かない: {e}"
        ) from e


def apply_install(home: str, present: bool, stamp: str) -> InstallResult:
    """present=True で設置、False で取り外し。

    設置で設定ファイルが無ければ作る。置き場のディレクトリが無い（そのエージェントが
    入っていない）ときは登録せず、skipped に理由を返す。Codex は hooks.json と
    config.toml を一組で書き、片方だけが書き換わった状態を残さない。
    """
    plan: list[tuple[str, str]] = []
    skipped: list[str] = []
    claude_dir = os.path.join(home, ".claude")
    claude = os.path.join(claude_dir, "settings.json")
    if os.path.isdir(claude_dir):
        if present or os.path.exists(claude):
            doc = json.loads(_read(claude, "{}"))
            doc, _, _ = set_pre_tool_use(doc, present, CLAUDE_MATCHER)
            plan.append((claude, json.dumps(doc, indent=2, ensure_ascii=False) + "\n"))
    elif present:
        skipped.append(f"Claude Code: {claude_dir} が無い")
    codex_dir = os.path.join(home, ".codex")
    codex_hooks = os.path.join(codex_dir, "hooks.json")
    codex_config = os.path.join(codex_dir, "config.toml")
    if os.path.isdir(codex_dir):
        if present or os.path.exists(codex_hooks) or os.path.exists(codex_config):
            doc = json.loads(_read(codex_hooks, '{"hooks": {}}'))
            doc, index, removed = set_pre_tool_use(doc, present, CODEX_MATCHER)
            plan.append(
                (codex_hooks, json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
            )
            real = os.path.join(os.path.realpath(codex_dir), "hooks.json")
            key = None if index is None else f"{real}:pre_tool_use:{index}:0"
            trusted = codex_trusted_hash(_hook_group(CODEX_MATCHER))
            config_text = set_codex_trust(_read(codex_config, ""), key, trusted)
            if removed:
                config_text = set_codex_trust(
                    shift_trust_keys(config_text, real, removed), key, trusted
                )
            _ensure_toml(config_text, codex_config)
            plan.append((codex_config, config_text))
    elif present:
        skipped.append(f"Codex: {codex_dir} が無い")
    return InstallResult(_write_all(plan, stamp), skipped)


CHECK_USAGE = "upstream-guard check [--cwd <dir> | --no-cwd] [--workspace-root <dir>] [--] '<command>'"


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[1] == "hook":
        code, message = hook_main(sys.stdin.read(), os.environ)
        if message:
            print(message, file=sys.stderr if code == 2 else sys.stdout)
        return code
    if len(argv) >= 3 and argv[1] == "check":
        # 判定だけを返す入口。コマンドは実行せず、読むのは作業ディレクトリの git の設定だけ。
        #   upstream-guard check [--cwd <dir> | --no-cwd] [--workspace-root <dir>] [--] '<command>'
        # --no-cwd と --workspace-root は、cwd の無い Cursor の入力を再現する（フックと同じ locate を通す）
        rest = argv[2:]
        cwd: str | None = os.getcwd()
        roots: list[str] = []
        while rest[:1] in (["--cwd"], ["--no-cwd"], ["--workspace-root"]):
            if rest[0] == "--no-cwd":
                cwd, rest = None, rest[1:]
            elif len(rest) >= 2 and rest[0] == "--cwd":
                cwd, rest = os.path.abspath(rest[1]), rest[2:]
            elif len(rest) >= 2 and rest[0] == "--workspace-root" and not roots:
                roots, rest = [os.path.abspath(rest[1])], rest[2:]
            else:
                break
        if rest[:1] == ["--"]:
            rest = rest[1:]
        if len(rest) != 1:
            print(f"usage: {CHECK_USAGE}", file=sys.stderr)
            return 64
        payload = {"cwd": cwd, "tool_input": {"command": rest[0], "cwd": ""}}
        if roots:
            payload["workspace_roots"] = roots
        where = locate(payload, os.environ, os.path.isdir, os.path.realpath)
        verdict = check(rest[0], where, os.environ)
        detail = _redact(verdict.warning if verdict.kind == "warn" else verdict.reason)
        print(verdict.kind + ("\n" + detail if detail else ""))
        return 0 if verdict.allowed else 2
    if len(argv) == 2 and argv[1] in ("install", "uninstall"):
        import time

        home = os.path.expanduser("~")
        result = apply_install(
            home, argv[1] == "install", time.strftime("%Y%m%d%H%M%S")
        )
        for path in result.written:
            print(f"{argv[1]}: {path}")
        for reason in result.skipped:
            print(f"{argv[1]}: 登録できなかった: {reason}", file=sys.stderr)
        return 1 if result.skipped else 0
    print(
        f"usage: upstream-guard hook < payload.json | {CHECK_USAGE.removeprefix('upstream-guard ')} | install | uninstall",
        file=sys.stderr,
    )
    return 64


if __name__ == "__main__":
    sys.exit(main(sys.argv))
