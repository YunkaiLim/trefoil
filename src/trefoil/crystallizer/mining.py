"""Find action sequences that repeat across sessions and turn each into a tool proposal.

A command becomes a *shape*: the program, its subcommand words and its flags are
literal, everything else is a slot. A run of consecutive commands whose shapes
repeat in enough sessions is a candidate; slots whose value never changes become
literals, the others become inputs.

Nothing here executes anything, and nothing free-form from a transcript is copied
into a proposal: names and descriptions are built from program and subcommand
words only, and a slot holding free text always stays an input.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import shlex
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from trefoil.crystallizer.transcripts import Action, Session

# Leading words that are part of the command's identity, per program.
SUBCOMMAND_DEPTH = {
    "git": 1, "uv": 2, "npm": 2, "pnpm": 2, "yarn": 2, "cargo": 1, "go": 1, "docker": 2, "gh": 2,
    "kubectl": 1, "pip": 1, "pip3": 1, "poetry": 2, "python": 1, "python3": 1, "py": 1, "make": 0,
    "ruff": 1, "dotnet": 1, "gradle": 1, "mvn": 1, "terraform": 1,
}  # fmt: skip
_PROGRAM = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,63}")
_WORD = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_FLAG_WITH_VALUE = re.compile(r"(--[A-Za-z0-9][A-Za-z0-9_-]*=)(.+)", re.DOTALL)
_SHELL_ONLY = set("$`*?~!#{}")  # an argv run would not expand these, so such commands are not mined
_LITERAL_LIMIT = 80
REPLAY_CASES = 5
_SHELL_TOOL = "Bash"  # the call a sequence is compared against when estimating tokens


@dataclass(frozen=True)
class Slot:
    value: str
    prefix: str = ""
    hint: str = ""


@dataclass(frozen=True)
class Shape:
    """One command, split into literal tokens and slots."""

    tokens: tuple[str | Slot, ...]
    words: tuple[str, ...]  # program and subcommand words, for names and descriptions

    @property
    def key(self) -> tuple[str, ...]:
        return tuple(token if isinstance(token, str) else f"{token.prefix}\x00" for token in self.tokens)

    @property
    def slots(self) -> tuple[Slot, ...]:
        return tuple(token for token in self.tokens if isinstance(token, Slot))

    @property
    def argv(self) -> list[str]:
        return [token if isinstance(token, str) else token.prefix + token.value for token in self.tokens]


def _split(command: str, separator: str) -> list[str]:
    parts = []
    start = 0
    quote = ""
    for i, char in enumerate(command):
        if quote:
            if char == quote:
                quote = ""
        elif char in ("'", '"'):
            quote = char
        elif command.startswith(separator, i):
            parts.append(command[start:i].strip())
            start = i + len(separator)
    return [*parts, command[start:].strip()]


def shape_of(command: str) -> Shape | None:
    """One step, optionally a pipeline of literal programs and argument templates."""
    stages = _split(command, "|")
    if len(stages) == 1:
        return _simple(command)
    tokens, words = [], []
    for stage in stages:
        shape = _simple(stage)
        if shape is None:
            return None
        if tokens:
            tokens.append("|")
        tokens.extend(shape.tokens)
        words.extend(shape.words)
    return Shape(tuple(tokens), tuple(words))


def _simple(command: str) -> Shape | None:
    """The shape of a plain command, or None when it needs a shell or cannot be parsed."""
    if "\n" in command or "\x00" in command or "[REDACTED" in command:
        return None
    if re.search(r"\\\s", command) or re.search(r"""\\["']""", command):
        return None
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.escape = ""
    lexer.commenters = ""
    lexer.whitespace_split = True
    try:
        parts = list(lexer)
    except ValueError:
        return None
    if not parts or not _PROGRAM.fullmatch(parts[0]) or "=" in parts[0]:
        return None
    for part in parts:
        if not part or set(part) <= set("();<>|&") or _SHELL_ONLY & set(part):
            return None  # pipes, redirects, expansions, globs: not something an argv run reproduces
    program = parts[0]
    if program.lower() in {"cd", "pushd", "popd", "set-location", "export", "set"}:
        return None
    depth = SUBCOMMAND_DEPTH.get(program, 0)
    tokens: list[str | Slot] = [program]
    words = [program]
    positional = 0
    previous_flag = ""
    for part in parts[1:]:
        if part.startswith("-") and part != "-":
            match = _FLAG_WITH_VALUE.fullmatch(part)
            if match:
                tokens.append(Slot(match.group(2), prefix=match.group(1), hint=match.group(1).strip("-=")))
                previous_flag = ""
            else:
                tokens.append(part)
                previous_flag = part.lstrip("-") if part.startswith("--") else ""
            continue
        positional += 1
        if positional <= depth and len(words) == positional and _WORD.fullmatch(part):
            tokens.append(part)
            words.append(part)
        else:
            tokens.append(Slot(part, hint=previous_flag))
        previous_flag = ""
    return Shape(tuple(tokens), tuple(words))


@dataclass(frozen=True)
class MiningSettings:
    min_sessions: int = 2
    min_occurrences: int = 3
    min_steps: int = 2
    max_steps: int = 6


@dataclass
class Proposal:
    """A candidate tool, complete with the recorded runs it will be replayed against."""

    name: str
    domain: str
    description: str
    input_schema: dict[str, Any]
    steps: list[dict[str, Any]]
    replay: list[dict[str, Any]]
    occurrences: int
    sessions: int
    vendors: list[str]
    models: dict[str, int]  # model -> sessions in which the sequence appeared
    tokens_before: int  # per use, averaged: the separate calls seen in the transcripts
    tokens_after: int  # per use, averaged: one call to this tool
    last_seen: str = ""
    classification: str = "write"
    reasons: list[str] = field(default_factory=list)

    @property
    def signature(self) -> str:
        return signature_of(self.steps)

    def definition(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "domain": self.domain,
            "description": self.description,
            "classification": self.classification,
            "input_schema": self.input_schema,
            "steps": self.steps,
            "replay": self.replay,
        }


def signature_of(steps: Sequence[dict[str, Any]]) -> str:
    """Identity of a tool's behaviour: its steps with input names removed."""
    plain = [[token if isinstance(token, str) else {"prefix": token.get("prefix", "")} for token in step["argv"]] for step in steps]
    return hashlib.sha256(json.dumps(plain, sort_keys=True).encode()).hexdigest()[:16]


def estimate_tokens(text: str) -> int:
    """Rough token count: four characters per token (see DECISIONS.md)."""
    return math.ceil(len(text) / 4)


@dataclass(frozen=True)
class _Occurrence:
    session: int
    start: int
    shapes: tuple[Shape, ...]
    actions: tuple[Action, ...]

    @property
    def values(self) -> tuple[str, ...]:
        return tuple(slot.value for shape in self.shapes for slot in shape.slots)


def skipped_actions(sessions: Sequence[Session]) -> dict[str, int]:
    reasons = Counter()
    for session in sessions:
        for action in session.actions:
            if not action.ok:
                reasons["failed"] += 1
            elif "[REDACTED" in action.command:
                reasons["redacted"] += 1
            elif any(shape_of(c) is None for c in _split(action.command, "&&")):
                reasons["unsupported syntax"] += 1
    return dict(reasons)


def _expand(session: Session) -> Session:
    actions = []
    for action in session.actions:
        chain = _split(action.command, "&&")
        if not action.ok or any(shape_of(c) is None for c in chain):
            actions.append(replace(action, ok=False))
            continue
        if len(chain) > 1:
            actions.append(Action("", False, ""))  # keep the chain separate from neighbouring calls
        for i, part in enumerate(chain):
            actions.append(replace(action, command=part, output=action.output if i == len(chain) - 1 else ""))
        if len(chain) > 1:
            actions.append(Action("", False, ""))
    return replace(session, actions=tuple(actions))


def mine(sessions: Sequence[Session], settings: MiningSettings = MiningSettings()) -> list[Proposal]:
    """Proposals for every qualifying repeated sequence, longest first, without overlaps."""
    sessions = [_expand(session) for session in sessions]
    shaped: list[list[Shape | None]] = [
        [shape_of(action.command) if action.ok else None for action in session.actions] for session in sessions
    ]
    candidates: dict[tuple[tuple[str, ...], ...], list[_Occurrence]] = {}
    for index, shapes in enumerate(shaped):
        for length in range(settings.min_steps, settings.max_steps + 1):
            for start in range(0, len(shapes) - length + 1):
                window = shapes[start : start + length]
                if any(shape is None for shape in window):
                    continue
                key = tuple(shape.key for shape in window)  # type: ignore[union-attr]
                candidates.setdefault(key, []).append(
                    _Occurrence(index, start, tuple(window), tuple(sessions[index].actions[start : start + length]))  # type: ignore[arg-type]
                )
    ranked = sorted(candidates.items(), key=lambda item: (-len(item[0]), -len(item[1]), item[0]))
    covered: set[tuple[int, int]] = set()
    proposals: list[Proposal] = []
    names: set[str] = set()
    for key, occurrences in ranked:
        free: list[_Occurrence] = []
        taken: set[tuple[int, int]] = set()
        for occurrence in occurrences:
            cells = {(occurrence.session, occurrence.start + offset) for offset in range(len(key))}
            if cells & covered or cells & taken:
                continue
            free.append(occurrence)
            taken |= cells
        if len(free) < settings.min_occurrences or len({item.session for item in free}) < settings.min_sessions:
            continue
        covered |= taken
        proposal = _propose(free, sessions, names)
        names.add(proposal.name)
        proposals.append(proposal)
    return proposals


def _propose(occurrences: list[_Occurrence], sessions: Sequence[Session], names: set[str]) -> Proposal:
    first = occurrences[0]
    columns = list(zip(*(occurrence.values for occurrence in occurrences), strict=True)) if first.values else []
    slots = [slot for shape in first.shapes for slot in shape.slots]
    # Which slot becomes which input. Slots that always move together share one input.
    params: dict[tuple[str, ...], str] = {}
    slot_param: list[str | None] = []
    used: set[str] = set()
    for position, column in enumerate(columns):
        constant = len(set(column)) == 1
        if constant and _safe_literal(column[0]):
            slot_param.append(None)  # always the same short token: part of the tool
            continue
        if not constant and column in params:
            slot_param.append(params[column])
            continue
        name = _param_name(slots[position], _owner(first.shapes, position), used)
        used.add(name)
        if not constant:
            params[column] = name
        slot_param.append(name)

    steps: list[dict[str, Any]] = []
    cursor = 0
    for shape in first.shapes:
        argv: list[Any] = []
        for token in shape.tokens:
            if isinstance(token, str):
                argv.append(token)
                continue
            param = slot_param[cursor]
            cursor += 1
            if param is None:
                argv.append(token.prefix + token.value)
            elif token.prefix:
                argv.append({"param": param, "prefix": token.prefix})
            else:
                argv.append({"param": param})
        steps.append({"argv": argv})

    ordered = list(dict.fromkeys(name for name in slot_param if name))
    schema = {
        "type": "object",
        "properties": {name: {"type": "string"} for name in ordered},
        "required": ordered,
        "additionalProperties": False,
    }
    name = _tool_name(first.shapes, names)
    replay: list[dict[str, Any]] = []
    before = after = 0
    for occurrence in occurrences:
        inputs = {param: value for param, value in zip(slot_param, occurrence.values, strict=True) if param}
        # Each intermediate response is read again on subsequent turns. A
        # combined call returns the outputs together, with one response envelope.
        for index, action in enumerate(occurrence.actions):
            output = estimate_tokens(action.output)
            envelope = estimate_tokens(json.dumps({"role": "tool", "content": ""}))
            before += output * (len(occurrence.actions) - index) + envelope
            after += output
        after += envelope
        before += sum(estimate_tokens(json.dumps({"name": _SHELL_TOOL, "input": {"command": action.command}})) for action in occurrence.actions)
        after += estimate_tokens(json.dumps({"name": name, "input": inputs}))
        if len(replay) < REPLAY_CASES and inputs not in [case["inputs"] for case in replay]:
            replay.append(
                {
                    "inputs": inputs,
                    "steps": [
                        {"argv": shape.argv, "exit_code": action.exit_code or 0, "output": action.output}
                        for shape, action in zip(occurrence.shapes, occurrence.actions, strict=True)
                    ],
                }
            )
    seen = sorted({occurrence.session for occurrence in occurrences})
    models: dict[str, int] = {}
    for index in seen:
        model = sessions[index].model or "unknown"
        models[model] = models.get(model, 0) + 1
    stamps = [sessions[index].started for index in seen if sessions[index].started]
    summary = ", ".join(" ".join(shape.words) for shape in first.shapes)
    inputs_note = "no inputs" if not ordered else f"{len(ordered)} input{'s' if len(ordered) != 1 else ''}"
    return Proposal(
        name=name,
        domain=_domain(first.shapes[0].words[0]),
        description=f"Runs in order: {summary} ({len(steps)} steps, {inputs_note}). Stops at the first step that fails.",
        input_schema=schema,
        steps=steps,
        replay=replay,
        occurrences=len(occurrences),
        sessions=len(seen),
        vendors=sorted({sessions[index].vendor for index in seen}),
        models=models,
        tokens_before=round(before / len(occurrences)),
        tokens_after=round(after / len(occurrences)),
        last_seen=max(stamps).isoformat() if stamps else "",
    )


def _safe_literal(value: str) -> bool:
    """A constant slot may be baked into the tool only when it cannot carry prose."""
    return chr(92) not in value and len(value) <= _LITERAL_LIMIT and not any(char.isspace() for char in value)


def _owner(shapes: Sequence[Shape], position: int) -> Shape:
    for shape in shapes:
        if position < len(shape.slots):
            return shape
        position -= len(shape.slots)
    raise IndexError(position)


def _param_name(slot: Slot, shape: Shape, used: set[str]) -> str:
    base = _identifier(slot.hint) or f"{_identifier(shape.words[-1]) or 'arg'}_arg"
    name, counter = base, 2
    while name in used:
        name, counter = f"{base}_{counter}", counter + 1
    return name


def _identifier(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return cleaned if cleaned and cleaned[0].isalpha() else (f"p_{cleaned}" if cleaned else "")


def _domain(program: str) -> str:
    return _identifier(program.rsplit(".", 1)[0] if program.lower().endswith((".exe", ".cmd", ".bat")) else program) or "misc"


def _tool_name(shapes: Sequence[Shape], taken: set[str]) -> str:
    parts: list[str] = []
    previous = ""
    for shape in shapes:
        words = [_identifier(word) for word in shape.words]
        if words[0] == previous and len(words) > 1:
            words = words[1:]
        previous = _identifier(shape.words[0])
        parts.extend(word for word in words if word)
    base = "_".join(parts)[:48].strip("_") or "tool"
    name, counter = base, 2
    while name in taken:
        name, counter = f"{base}_{counter}", counter + 1
    return name
