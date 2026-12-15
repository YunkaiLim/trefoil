"""A submitted bot: checked before it is accepted, then run in a process of its own.

Three limits come from the owner's rules for the main mode (docs/REQUIREMENTS.md): a size cap,
a fixed interface (``choose(view)`` and a short list of modules, so no network and no files),
and a clock and a memory limit on every move. The check and the child's short builtins keep
an honest bot inside the rules. They are not a security boundary: a bot is code written by
the owner's own agents on the owner's machine, and it is treated as careless, not hostile."""

from __future__ import annotations

import ast
import json
import queue
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from trefoil.arena.limits import Size, count_tokens

ALLOWED_IMPORTS = ("bisect", "collections", "copy", "functools", "heapq", "itertools", "math", "operator", "random")
BANNED_NAMES = frozenset({
    "eval", "exec", "compile", "open", "input", "globals", "locals", "vars", "getattr", "setattr", "delattr",
    "breakpoint", "exit", "quit", "help", "memoryview", "dir", "id",
})
METHOD_NAMES = frozenset({
    "__init__", "__repr__", "__eq__", "__lt__", "__le__", "__gt__", "__ge__", "__hash__", "__len__", "__iter__",
    "__contains__", "__getitem__", "__setitem__", "__call__", "__bool__", "__add__", "__sub__", "__mul__",
})
_CHILD = Path(__file__).with_name("_botproc.py")


def check_source(source: str, cap: int) -> tuple[Size, list[str]]:
    """``(size, problems)``. An empty list means the bot is accepted."""
    size = count_tokens(source)
    if size.problem:
        return size, [size.problem]
    problems: list[str] = []
    if size.tokens > cap:
        problems.append(f"{size.tokens} code tokens, over the cap of {cap}")
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError) as exc:
        return size, problems + [f"not valid Python: {exc}"]
    has_choose = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] not in ALLOWED_IMPORTS:
                    allowed = ", ".join(ALLOWED_IMPORTS)
                    problems.append(f"line {node.lineno}: import of {alias.name} (allowed: {allowed})")
        elif isinstance(node, ast.ImportFrom):
            if node.level or (node.module or "").split(".")[0] not in ALLOWED_IMPORTS:
                problems.append(f"line {node.lineno}: import from {node.module or '.'}")
        elif isinstance(node, ast.Name):
            if node.id in BANNED_NAMES or (node.id.startswith("__") and node.id != "__name__"):
                problems.append(f"line {node.lineno}: the name {node.id} is not available to a bot")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__") and node.attr not in METHOD_NAMES:
                problems.append(f"line {node.lineno}: the attribute {node.attr} is not available to a bot")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name.startswith("__") and node.name not in METHOD_NAMES:
                problems.append(f"line {node.lineno}: the name {node.name} is not available to a bot")
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "choose":
            arguments = node.args
            has_choose = len(arguments.posonlyargs) + len(arguments.args) >= 1 or arguments.vararg is not None
    if not has_choose:
        problems.append("no top-level function choose(view)")
    return size, sorted(set(problems))


@dataclass(frozen=True)
class Reply:
    action: Any = None
    problem: str = ""  # "", "timeout", "crash", "dead", "bad answer" or "error: ..."
    ms: float = 0.0


class BotProcess:
    """One bot in one process, for one match at a time. ``start`` before a match, ``ask`` for
    each decision, ``close`` after. A bot that runs past its clock or dies is stopped (it is a
    process this object started) and answers "dead" until the next ``start``."""

    def __init__(self, path: Path, *, move_ms: int = 250, load_ms: int = 5000, memory_mb: int = 256, python: str = ""):
        self.path = Path(path)
        self.move_ms = move_ms
        self.load_ms = load_ms
        self.memory_mb = memory_mb
        self.python = python or sys.executable
        self.memory_limited = False
        self._proc: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()

    def start(self, seed: int) -> str:
        """Start the process and load the bot. Returns a problem, or "" when it is ready."""
        self.close()
        command = [self.python, "-I", "-S", str(_CHILD), str(self.path), str(self.memory_mb), ",".join(ALLOWED_IMPORTS)]
        try:
            proc = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", bufsize=1,
            )
        except OSError as exc:
            return f"crash: {exc}"
        lines: queue.Queue[str | None] = queue.Queue()

        def pump() -> None:
            try:
                for line in proc.stdout:  # type: ignore[union-attr]
                    lines.put(line)
            except (OSError, ValueError):
                pass
            lines.put(None)

        threading.Thread(target=pump, daemon=True).start()
        self._proc, self._lines = proc, lines
        reply, problem, _ = self._exchange({"hello": seed}, self.load_ms)
        if problem:
            self.close()
            return problem
        if not reply.get("ready"):
            self.close()
            return "bad answer"
        self.memory_limited = bool(reply.get("memory_limited"))
        return ""

    def ask(self, view: Any) -> Reply:
        reply, problem, ms = self._exchange({"view": view}, self.move_ms)
        if problem:
            return Reply(None, problem, ms)
        if "action" not in reply:
            return Reply(None, "bad answer", ms)
        return Reply(reply["action"], "", ms)

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
        for stream in (proc.stdin, proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except (OSError, ValueError):
                pass

    def _exchange(self, message: dict[str, Any], limit_ms: int) -> tuple[dict[str, Any], str, float]:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            self.close()
            return {}, "dead", 0.0
        started = time.perf_counter()
        try:
            proc.stdin.write(json.dumps(message) + "\n")  # type: ignore[union-attr]
            proc.stdin.flush()  # type: ignore[union-attr]
        except (OSError, ValueError):
            self.close()
            return {}, "crash", 0.0
        try:
            line = self._lines.get(timeout=max(limit_ms, 1) / 1000)
        except queue.Empty:
            self.close()
            return {}, "timeout", float(limit_ms)
        ms = (time.perf_counter() - started) * 1000
        if line is None:
            self.close()
            return {}, "crash", ms
        try:
            reply = json.loads(line)
        except ValueError:
            return {}, "bad answer", ms
        if not isinstance(reply, dict):
            return {}, "bad answer", ms
        if "error" in reply:
            return {}, "error: " + " ".join(str(reply["error"]).split())[:200], ms
        return reply, "", ms
