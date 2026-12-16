"""Readers for local session logs. Each turns a log into ``Session(vendor, model, actions)``.

Only structured shell calls made by the assistant are read as actions, each with
its recorded result. Message text, web pages and tool output are data: they are
kept only as the recorded result of a command and never interpreted.
"""

from __future__ import annotations

import ast
import gzip
import lzma
import re
import json
import shlex
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import IO, Any

from trefoil.crystallizer.redact import redact

OUTPUT_LIMIT = 2000  # characters of each recorded result that are kept
_SHELL_TOOLS_CLAUDE = {"Bash"}
_SHELL_TOOLS_CODEX = {"shell", "shell_command", "exec_command", "local_shell", "container.exec"}
_SHELL_WRAPPERS = ({"bash", "sh", "zsh"}, {"-lc", "-c"})
MAX_FILE_BYTES = 200 * 1024 * 1024


@dataclass(frozen=True)
class Action:
    """One shell command the assistant ran, and what came back."""

    command: str
    ok: bool
    output: str
    exit_code: int | None = None


@dataclass(frozen=True)
class Session:
    vendor: str  # "claude" or "codex"
    session_id: str
    model: str
    actions: tuple[Action, ...]
    source: str
    started: datetime | None = None
    redactions: int = 0


TRANSCRIPT_GLOBS = ("*.jsonl", "*.jsonl.gz", "*.jsonl.xz")  # the last two: copies `trefoil sessions` archived


def find_transcripts(paths: Iterable[Path]) -> list[Path]:
    """``.jsonl`` files (plain, or compressed by ``trefoil sessions``) under the given files and
    folders: plain files first, then compressed ones, each sorted."""
    found: set[Path] = set()
    for path in paths:
        path = Path(path).expanduser()
        if path.is_file():
            found.add(path)
        elif path.is_dir():
            for pattern in TRANSCRIPT_GLOBS:
                found.update(item for item in path.rglob(pattern) if item.is_file())
    return sorted(found, key=lambda item: (item.suffix in {".gz", ".xz"}, item))


def read_sessions(paths: Iterable[Path]) -> tuple[list[Session], list[str]]:
    """Read every transcript found. Returns sessions and notes about files that were skipped.
    A session found twice (its original and its archived copy) is counted once, from the
    original."""
    sessions: list[Session] = []
    notes: list[str] = []
    seen: set[tuple[str, str]] = set()
    twice = 0
    for path in find_transcripts(paths):
        try:
            session = read_session(path)
        except (OSError, EOFError, lzma.LZMAError) as exc:  # the last two: a damaged compressed copy
            notes.append(f"{path}: cannot read: {getattr(exc, 'strerror', None) or exc}")
            continue
        if session is None:
            notes.append(f"{path}: not a Claude Code or Codex session log, 0 actions")
        elif session.session_id and (session.vendor, session.session_id) in seen:
            twice += 1
        elif session.actions:
            seen.add((session.vendor, session.session_id))
            sessions.append(session)
        else:
            notes.append(f"{path}: unsupported format, 0 actions")
    if twice:
        notes.append(f"{twice} file(s) held a session already read from another file (an archived copy); counted once")
    return sessions, notes


def read_session(path: Path) -> Session | None:
    path = Path(path)
    if path.stat().st_size > MAX_FILE_BYTES:
        raise OSError(0, f"larger than {MAX_FILE_BYTES // (1024 * 1024)} MB")
    records: list[Mapping[str, Any]] = []
    redactions = 0
    with _open_text(path) as handle:
        for line in handle:
            clean, count = redact(line)  # before parsing: nothing downstream sees a secret
            redactions += count
            try:
                record = json.loads(clean)
            except ValueError:
                continue
            if isinstance(record, dict):
                records.append(record)
    vendor = _detect(records)
    if vendor == "claude":
        return _claude(records, str(path), redactions)
    if vendor == "codex":
        return _codex(records, str(path), redactions)
    return None


def _open_text(path: Path) -> IO[str]:
    """A transcript as text: plain, or a ``.gz`` / ``.xz`` copy from ``trefoil sessions``."""
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    if path.suffix == ".xz":
        return lzma.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open("r", encoding="utf-8", errors="replace")


def _detect(records: list[Mapping[str, Any]]) -> str | None:
    for record in records[:50]:
        kind = record.get("type")
        if kind in {"session_meta", "response_item", "turn_context", "event_msg", "custom_tool_call", "function_call", "function_call_output"}:
            return "codex"
        if kind in {"user", "assistant"} and isinstance(record.get("message"), dict):
            return "claude"
        if "sessionId" in record and "uuid" in record:
            return "claude"
    return None


# -- Claude Code ------------------------------------------------------------------------


def _claude(records: list[Mapping[str, Any]], source: str, redactions: int) -> Session:
    calls: dict[str, str] = {}
    order: list[str] = []
    results: dict[str, tuple[bool, str]] = {}
    session_id = model = ""
    started = None
    for record in records:
        session_id = session_id or str(record.get("sessionId") or "")
        started = started or _moment(record.get("timestamp"))
        message = record.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), list):
            continue
        if record.get("type") == "assistant":
            model = model or str(message.get("model") or "")
            for block in message["content"]:
                if not isinstance(block, dict) or block.get("type") != "tool_use" or block.get("name") not in _SHELL_TOOLS_CLAUDE:
                    continue
                command = (block.get("input") or {}).get("command") if isinstance(block.get("input"), dict) else None
                if isinstance(command, str) and command.strip() and isinstance(block.get("id"), str):
                    calls[block["id"]] = command.strip()
                    order.append(block["id"])
        elif record.get("type") == "user":
            for block in message["content"]:
                if isinstance(block, dict) and block.get("type") == "tool_result" and isinstance(block.get("tool_use_id"), str):
                    results[block["tool_use_id"]] = (not block.get("is_error"), _text(block.get("content")))
    actions = tuple(
        Action(command=calls[call_id], ok=results[call_id][0], output=_clip(results[call_id][1]))
        for call_id in order
        if call_id in results
    )
    return Session("claude", session_id or Path(source).stem, model, actions, source, started, redactions)


# -- Codex ----------------------------------------------------------------------------------


def _codex(records: list[Mapping[str, Any]], source: str, redactions: int) -> Session:
    calls: dict[str, str] = {}
    order: list[str] = []
    results: dict[str, tuple[bool, str, int | None]] = {}
    helpers: set[str] = set()
    custom: dict[str, list[str]] = {}
    session_id = model = ""
    started = None
    for record in records:
        started = started or _moment(record.get("timestamp"))
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else record
        kind = payload.get("type") if payload is not record else record.get("type")
        if record.get("type") == "session_meta":
            session_id = session_id or str(payload.get("id") or "")
            started = _moment(payload.get("timestamp")) or started
        if record.get("type") == "turn_context" or kind == "turn_context":
            model = model or str(payload.get("model") or "")
        if kind == "custom_tool_call" and payload.get("name") == "exec":
            call_id = payload.get("call_id")
            if isinstance(call_id, str):
                commands = _exec_commands(payload.get("input"), helpers)
                if commands:
                    custom[call_id] = commands
                    order.append(call_id)
        elif kind == "function_call" and payload.get("name") in _SHELL_TOOLS_CODEX:
            command = _codex_command(_json(payload.get("arguments")))
            call_id = payload.get("call_id")
            if command and isinstance(call_id, str):
                calls[call_id] = command
                order.append(call_id)
        elif kind == "local_shell_call":
            action = payload.get("action") if isinstance(payload.get("action"), dict) else {}
            command = _codex_command(action)
            call_id = payload.get("call_id")
            if command and isinstance(call_id, str):
                calls[call_id] = command
                order.append(call_id)
        elif kind in {"function_call_output", "local_shell_call_output", "custom_tool_call_output"} and isinstance(payload.get("call_id"), str):
            results[payload["call_id"]] = _codex_result(payload.get("output"))
    actions = []
    for call_id in order:
        if call_id not in results:
            continue
        ok, output, code = results[call_id]
        commands = custom.get(call_id) or [calls[call_id]]
        for i, command in enumerate(commands):
            actions.append(Action(command, ok, _clip(output) if i == len(commands) - 1 else "", code))
    return Session("codex", session_id or Path(source).stem, model, tuple(actions), source, started, redactions)


# Literal argument extraction only. Never evaluate JavaScript or substitutions.
_LITERAL = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)"""
_CALL = re.compile(
    r"""(?:\btools\.exec_command\s*\(\s*\{\s*["']?cmd["']?\s*:\s*"""
    r"""|\beval\(load\(["'](?P<helper>\w+)["']\)\)\(\s*)"""
    r"""(?:String\.raw)?(?P<literal>""" + _LITERAL + r""")\s*(?=[,})])""", re.S,
)


def _exec_commands(value: Any, helpers: set[str]) -> list[str]:
    obj = _json(value)
    if isinstance(obj, dict):
        command = _codex_command(obj)
        return [command] if command else []
    if not isinstance(value, str):
        return []
    if "tools.exec_command" in value:
        helpers.update(re.findall(r"""store\(["'](\w+)["']\s*,""", value))
    commands = []
    for match in _CALL.finditer(value):
        if match["helper"] and match["helper"] not in helpers:
            continue
        literal = match["literal"]
        if literal[0] == "`" and chr(36) + "{" in literal:
            continue
        try:
            body = literal[1:-1]
            if "String.raw" in match[0]:
                command = body
            elif literal[0] == "`":
                command = ast.literal_eval('"""' + body.replace('"""', r'\"\"\"') + '"""')
            else:
                command = ast.literal_eval(literal)
        except (SyntaxError, ValueError):
            continue
        if isinstance(command, str) and command.strip():
            commands.append(redact(command.strip())[0])
    return commands


def _codex_command(arguments: Any) -> str:
    if not isinstance(arguments, dict):
        return ""
    command = arguments.get("command", arguments.get("cmd"))
    if isinstance(command, str):
        return command.strip()
    if isinstance(command, list) and command and all(isinstance(item, str) for item in command):
        if len(command) == 3 and command[0].rsplit("/", 1)[-1] in _SHELL_WRAPPERS[0] and command[1] in _SHELL_WRAPPERS[1]:
            return command[2].strip()  # ["bash", "-lc", "git status"] -> "git status"
        return shlex.join(command)
    return ""


def _codex_result(output: Any) -> tuple[bool, str, int | None]:
    parsed = _json(output) if isinstance(output, str) else output
    if isinstance(parsed, dict):
        metadata = parsed.get("metadata") if isinstance(parsed.get("metadata"), dict) else {}
        exit_code = metadata.get("exit_code", parsed.get("exit_code"))
        exit_code = exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None
        text = parsed.get("output", parsed.get("stdout", ""))
        return (exit_code in (0, None), _text(text), exit_code)
    text = _text(output)
    codes = re.findall(r'(?i)(?:Process exited with code |"exit_code"\s*:\s*)(-?\d+)', text)
    return (all(int(n) == 0 for n in codes), text, int(codes[-1]) if codes else None)


# -- shared -----------------------------------------------------------------------------------


def _json(text: Any) -> Any:
    if not isinstance(text, str):
        return text
    try:
        return json.loads(text)
    except ValueError:
        return None


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(block.get("text", "")) for block in content if isinstance(block, dict) and block.get("type") == "text")
    return "" if content is None else str(content)


def _clip(text: str) -> str:
    return text if len(text) <= OUTPUT_LIMIT else text[:OUTPUT_LIMIT] + "\n[cut]"


def _moment(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def iter_actions(sessions: Iterable[Session]) -> Iterator[Action]:
    for session in sessions:
        yield from session.actions
