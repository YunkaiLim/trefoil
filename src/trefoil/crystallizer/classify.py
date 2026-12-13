"""Read-only or write. An allowlist: a tool is read-only only when every step is a known read-only form.

Anything not recognised is ``write``, so a new or unusual command can never be
enabled without the user's approval (see DECISIONS.md).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

READ_ONLY = "read-only"
WRITE = "write"

Token = Any  # a literal string or {"param": name, "prefix": optional}

_GIT_READ = {"status", "log", "diff", "show", "rev-parse", "ls-files", "blame", "describe", "shortlog", "grep"}
_GIT_BRANCH_FLAGS = {"--show-current", "-a", "-r", "-v", "-vv", "--list", "--all", "--remotes"}
_PLAIN_READERS = {"ls", "cat", "head", "tail", "wc", "pwd", "which", "whoami", "stat", "file", "du", "df", "grep", "echo", "where"}
_FIND_ACTIONS = {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"}
_CHECKERS = {"pytest", "mypy", "pyright"}
_WRAPPERS = (("uv", "run"), ("python", "-m"), ("python3", "-m"), ("py", "-m"), ("poetry", "run"))


def classify(steps: Sequence[dict[str, Any]]) -> tuple[str, list[str]]:
    """``(classification, reasons)``. Reasons name each step that is not known to be read-only."""
    reasons = []
    for number, step in enumerate(steps, start=1):
        problem = _step_problem(step["argv"])
        if problem:
            reasons.append(f"step {number}: {problem}")
    return (WRITE if reasons else READ_ONLY), reasons


def _literal(token: Token) -> str | None:
    return token if isinstance(token, str) else None


def _flags(args: Sequence[Token]) -> list[str]:
    """Literal flags, including the fixed front part of a ``--flag=<input>`` token."""
    found = []
    for token in args:
        if isinstance(token, str) and token.startswith("-"):
            found.append(token.split("=", 1)[0])
        elif isinstance(token, dict) and token.get("prefix"):
            found.append(str(token["prefix"]).rstrip("="))
    return found


def _step_problem(argv: Sequence[Token]) -> str:
    program = _literal(argv[0]) if argv else None
    if program is None:
        return "the program itself is an input"
    args = list(argv[1:])
    for wrapper in _WRAPPERS:
        if (program, *map(_literal, args[: len(wrapper) - 1])) == wrapper and len(args) >= len(wrapper):
            inner = _literal(args[len(wrapper) - 1])
            if inner is None:
                return f"`{' '.join(wrapper)}` runs a program chosen by an input"
            program, args = inner, args[len(wrapper) :]
            break
    rule = _RULES.get(program)
    if rule is None:
        return f"`{program}` is not a known read-only command"
    return rule(args)


def _git(args: Sequence[Token]) -> str:
    sub = _literal(args[0]) if args else None
    if any(flag.startswith("--output") for flag in _flags(args)):
        return "`git --output` writes a file"
    if sub in _GIT_READ:
        return ""
    if sub == "branch" and all(_literal(token) in _GIT_BRANCH_FLAGS for token in args[1:]):
        return ""
    return f"`git {sub or '<input>'}` is not a known read-only git command"


def _plain(args: Sequence[Token]) -> str:
    return ""


def _find(args: Sequence[Token]) -> str:
    acting = sorted(_FIND_ACTIONS & set(_flags(args)))
    return f"`find {acting[0]}` changes files or runs programs" if acting else ""


def _rg(args: Sequence[Token]) -> str:
    return "`rg --pre` runs another program" if any(flag.startswith("--pre") for flag in _flags(args)) else ""


def _checker(args: Sequence[Token]) -> str:
    return ""


def _ruff(args: Sequence[Token]) -> str:
    sub = _literal(args[0]) if args else None
    flags = set(_flags(args))
    if sub == "check" and not flags & {"--fix", "--unsafe-fixes", "--fix-only", "--add-noqa"}:
        return ""
    if sub == "format" and flags & {"--check", "--diff"}:
        return ""
    return "`ruff` may rewrite files in this form"


def _subcommands(program: str, allowed: set[str]) -> Callable[[Sequence[Token]], str]:
    def rule(args: Sequence[Token]) -> str:
        sub = _literal(args[0]) if args else None
        return "" if sub in allowed else f"`{program} {sub or '<input>'}` is not a known read-only command"

    return rule


_RULES: dict[str, Callable[[Sequence[Token]], str]] = {
    "git": _git,
    "find": _find,
    "rg": _rg,
    "ruff": _ruff,
    "cargo": _subcommands("cargo", {"test", "check"}),
    "go": _subcommands("go", {"test", "vet"}),
    "npm": _subcommands("npm", {"test"}),
    **{name: _plain for name in _PLAIN_READERS},
    **{name: _checker for name in _CHECKERS},
}
