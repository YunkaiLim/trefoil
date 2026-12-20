"""Task cards: YAML front matter plus a Markdown body describing one unit of work."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from trefoil.config import RESOURCE_CLASSES

WINDOW_POLICIES = ("normal", "backfill", "ignore")
CHECK_KINDS = ("command", "file_exists", "file_matches", "test_report", "screenshot", "diff_paths")
DEFAULT_TASK_TYPE = "general"
DEFAULT_COMMAND_TIMEOUT_S = 600.0
EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")  # lowest first
SEATS = ("commander", "executor", "writer")
RESOURCE_KINDS = ("slot", "lock", "ram_mb", "vram_mb")  # named kinds first, then amounts in MB

_CARD_KEYS = {
    "goal",
    "priority",
    "lane",
    "role",
    "task_type",
    "resource_class",
    "quota",
    "context",
    "done_when",
    "handoff_to",
    "effort",
    "skills",
    "resources",
    "seat",
    "owner_authorization",
    "category",
    "time_box_minutes",
    "rounds",
}
_RESOURCE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_FRONT_MATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)


class _CardLoader(yaml.SafeLoader):
    """Keep YAML 1.1 sexagesimal numbers as text, including bare clock times."""


def _plain_number(loader, node):
    if ":" in node.value:
        return node.value
    if node.tag.endswith(":int"):
        return loader.construct_yaml_int(node)
    return loader.construct_yaml_float(node)


for kind in ("int", "float"):
    _CardLoader.add_constructor("tag:yaml.org,2002:" + kind, _plain_number)


class CardError(ValueError):
    """Raised with every problem found in one card."""

    def __init__(self, source: str, problems: list[str]):
        self.source = source
        self.problems = list(problems)
        super().__init__(f"{source}: " + "; ".join(self.problems))


@dataclass(frozen=True)
class Quota:
    max_minutes: float | None = None
    max_turns: int | None = None
    window_policy: str = "normal"


@dataclass(frozen=True)
class Check:
    """One ``done_when`` entry in normalized form."""

    kind: str
    spec: Mapping[str, Any]

    def describe(self) -> str:
        spec = self.spec
        if self.kind == "command":
            run = spec["run"]
            return "command exits 0: " + (run if isinstance(run, str) else " ".join(run))
        if self.kind == "file_exists":
            return f"file exists and is not empty: {spec['path']}"
        if self.kind == "file_matches":
            if "pattern" in spec:
                return f"file {spec['path']} matches the pattern {spec['pattern']!r}"
            if "contains" in spec:
                return f"file {spec['path']} contains {spec['contains']!r}"
            return f"file {spec['path']} has SHA-256 {spec['sha256']}"
        if self.kind == "test_report":
            if spec.get("baseline"):
                return (f"test report {spec['path']} shows no failures outside the baseline {spec['baseline']} "
                        f"and at least {spec['min_passed']} passed")
            return f"test report {spec['path']} shows no failures and at least {spec['min_passed']} passed"
        if self.kind == "screenshot":
            return f"screenshot exists: {spec['path']}"
        base = spec.get("base") or "the commit at task start"
        return f"changes since {base} touch only: {', '.join(spec['allowed'])}"


@dataclass(frozen=True)
class TaskCard:
    goal: str
    lane: str
    resource_class: str
    done_when: tuple[Check, ...]
    role: str | None = None
    task_type: str = DEFAULT_TASK_TYPE
    quota: Quota = Quota()
    context: tuple[str, ...] = ()
    handoff_to: str | None = None
    body: str = ""
    source: str = ""
    priority: int = 0
    effort: str | None = None  # one of EFFORTS; None leaves the choice to the planner
    skills: tuple[str, ...] = ()
    resources: tuple[str, ...] = ()  # normalized "kind:value" entries, e.g. "slot:engine", "ram_mb:4000"
    seat: str | None = None  # one of SEATS
    owner_authorization: str | None = None  # put at the top of the brief, e.g. "the device is the user's own"
    category: str | None = None  # routing category; outcomes are kept per lane and category
    time_box_minutes: int | None = None
    rounds: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "priority": self.priority,
            "lane": self.lane,
            "role": self.role,
            "task_type": self.task_type,
            "resource_class": self.resource_class,
            "quota": {
                "max_minutes": self.quota.max_minutes,
                "max_turns": self.quota.max_turns,
                "window_policy": self.quota.window_policy,
            },
            "context": list(self.context),
            "done_when": [{"kind": check.kind, "spec": dict(check.spec)} for check in self.done_when],
            "handoff_to": self.handoff_to,
            "effort": self.effort,
            "skills": list(self.skills),
            "resources": list(self.resources),
            "seat": self.seat,
            "owner_authorization": self.owner_authorization,
            "category": self.category,
            "time_box_minutes": self.time_box_minutes,
            "rounds": self.rounds,
            "body": self.body,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TaskCard":
        quota = data.get("quota") or {}
        return cls(
            goal=data["goal"],
            priority=data.get("priority", 0),
            lane=data["lane"],
            role=data.get("role"),
            task_type=data.get("task_type", DEFAULT_TASK_TYPE),
            resource_class=data["resource_class"],
            quota=Quota(
                max_minutes=quota.get("max_minutes"),
                max_turns=quota.get("max_turns"),
                window_policy=quota.get("window_policy", "normal"),
            ),
            context=tuple(data.get("context") or ()),
            done_when=tuple(Check(item["kind"], dict(item["spec"])) for item in data["done_when"]),
            handoff_to=data.get("handoff_to"),
            effort=data.get("effort"),
            skills=tuple(data.get("skills") or ()),
            resources=tuple(data.get("resources") or ()),
            seat=data.get("seat"),
            owner_authorization=data.get("owner_authorization"),
            category=data.get("category"),
            time_box_minutes=data.get("time_box_minutes"),
            rounds=data.get("rounds"),
            body=data.get("body", ""),
            source=data.get("source", ""),
        )


def load_card(path: Path) -> TaskCard:
    path = Path(path)
    try:
        if path.is_dir():
            raise CardError(str(path), ["expected a task card file, got a directory"])
        raw = path.read_bytes()
        encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        text = raw.decode(encoding).replace("\r\n", "\n").replace("\r", "\n")
        if "\x00" in text:
            raise CardError(str(path), ["card must be UTF-8 (re-save as UTF-8)"])
    except UnicodeDecodeError as exc:
        raise CardError(str(path), ["card must be UTF-8 (re-save as UTF-8)"]) from exc
    except OSError as exc:
        raise CardError(str(path), [f"cannot read the file: {exc.strerror or exc}"]) from exc
    return parse_card(text, source=str(path))


def parse_card(text: str, source: str = "<card>") -> TaskCard:
    """Parse and validate a card. Raises ``CardError`` listing every problem."""
    if text.startswith("﻿"):
        text = text[1:]
    match = _FRONT_MATTER.match(text)
    if not match:
        raise CardError(source, ["the card must start with YAML front matter between two '---' lines"])
    try:
        meta = yaml.load(match.group(1), Loader=_CardLoader)
    except yaml.YAMLError as exc:
        raise CardError(source, [f"front matter is not valid YAML: {exc}"]) from exc
    if not isinstance(meta, dict):
        raise CardError(source, ["front matter must be a mapping of keys to values"])
    body = text[match.end() :].strip()

    problems: list[str] = []
    for key in meta:
        if key not in _CARD_KEYS:
            problems.append(f"unknown key {key!r}")

    priority = meta.get("priority", 0)
    if type(priority) is not int:
        problems.append("priority must be an integer")
    goal = meta.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        problems.append("goal is required and must be text")

    lane, role = _parse_lane(meta.get("lane"), meta.get("role"), problems)

    task_type = meta.get("task_type", DEFAULT_TASK_TYPE)
    if not isinstance(task_type, str) or not task_type.strip():
        problems.append("task_type must be text")

    resource_class = meta.get("resource_class")
    if resource_class not in RESOURCE_CLASSES:
        problems.append(f"resource_class is required and must be one of: {', '.join(RESOURCE_CLASSES)} (got {resource_class!r})")

    quota = _parse_quota(meta.get("quota"), problems)

    context = meta.get("context", [])
    if isinstance(context, str):
        context = [context]
    if not isinstance(context, list) or not all(isinstance(item, str) and item.strip() for item in context):
        problems.append("context must be a list of project-map slice ids")
        context = []

    checks = _parse_checks(meta.get("done_when"), problems)

    handoff_to = meta.get("handoff_to")
    if handoff_to is not None and (not isinstance(handoff_to, str) or not handoff_to.strip()):
        problems.append("handoff_to must be the path of a task card")

    effort = _choice(meta, "effort", EFFORTS, problems)
    seat = _choice(meta, "seat", SEATS, problems)
    skills = _names(meta, "skills", problems)
    resources = _resources(meta.get("resources"), problems)
    owner_authorization = _text(meta, "owner_authorization", problems)
    category = _text(meta, "category", problems)
    time_box_minutes = _positive_int(meta, "time_box_minutes", problems)
    rounds = _positive_int(meta, "rounds", problems)

    if problems:
        raise CardError(source, problems)
    return TaskCard(
        goal=goal.strip(), priority=priority,
        lane=lane,
        role=role,
        task_type=task_type.strip(),
        resource_class=resource_class,
        quota=quota,
        context=tuple(item.strip() for item in context),
        done_when=tuple(checks),
        handoff_to=handoff_to.strip() if handoff_to else None,
        effort=effort,
        skills=skills,
        resources=resources,
        seat=seat,
        owner_authorization=owner_authorization,
        category=category,
        time_box_minutes=time_box_minutes,
        rounds=rounds,
        body=body,
        source=source,
    )


def parse_resource(entry: Any) -> tuple[str, str]:
    """Split one resource entry into ``(kind, value)`` with the value normalized.

    ``"slot:engine"`` and ``{"lock": "engine"}`` name a slot or a lock; ``"ram_mb:4000"``
    and ``"vram_mb:6000"`` are amounts in MB. Raises ``ValueError`` saying what is wrong."""
    if isinstance(entry, dict) and len(entry) == 1:
        (kind, value), = entry.items()
    elif isinstance(entry, str) and ":" in entry:
        kind, value = entry.split(":", 1)
    else:
        raise ValueError(f"{entry!r} is not 'kind:value' (kinds: {', '.join(RESOURCE_KINDS)})")
    kind = str(kind).strip()
    if kind not in RESOURCE_KINDS:
        raise ValueError(f"{entry!r} has an unknown kind {kind!r} (kinds: {', '.join(RESOURCE_KINDS)})")
    if kind in ("slot", "lock"):
        name = str(value).strip() if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
        if not _RESOURCE_NAME.fullmatch(name):
            raise ValueError(f"{entry!r} needs a {kind} name of letters, digits, '.', '_' or '-'")
        return kind, name
    try:
        amount = math.nan if isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        amount = math.nan
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError(f"{entry!r} needs a positive number of MB")
    return kind, str(int(amount)) if amount.is_integer() else repr(amount)


def _choice(meta: Mapping[str, Any], key: str, choices: tuple[str, ...], problems: list[str]) -> str | None:
    value = meta.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or value.strip() not in choices:
        problems.append(f"{key} must be one of: {', '.join(choices)} (got {value!r})")
        return None
    return value.strip()


def _text(meta: Mapping[str, Any], key: str, problems: list[str]) -> str | None:
    value = meta.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        problems.append(f"{key} must be text")
        return None
    return value.strip()


def _names(meta: Mapping[str, Any], key: str, problems: list[str]) -> tuple[str, ...]:
    value = meta.get(key, [])
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        problems.append(f"{key} must be a list of names")
        return ()
    names = [item.strip() for item in value]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        problems.append(f"{key} lists {', '.join(repeated)} more than once")
    return tuple(dict.fromkeys(names))


def _resources(raw: Any, problems: list[str]) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        problems.append("resources must be a list such as [slot:engine, lock:engine, ram_mb:4000]")
        return ()
    entries: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, start=1):
        try:
            kind, value = parse_resource(item)
        except ValueError as exc:
            problems.append(f"resources[{index}] {exc}")
            continue
        entry = f"{kind}:{value}"
        key = kind if kind in ("ram_mb", "vram_mb") else entry  # one amount per kind, each name once
        if key in seen:
            problems.append(f"resources[{index}] repeats {key}")
            continue
        seen.add(key)
        entries.append(entry)
    return tuple(entries)


def _positive_int(meta: Mapping[str, Any], key: str, problems: list[str]) -> int | None:
    value = meta.get(key)
    if value is None:
        return None
    if type(value) is not int or value <= 0:
        problems.append(f"{key} must be a positive whole number")
        return None
    return value


def _parse_lane(lane: Any, role: Any, problems: list[str]) -> tuple[str, str | None]:
    if isinstance(lane, list):
        problems.append("lane must name one lane, not a list")
        return "", None
    if isinstance(lane, dict):
        extra = set(lane) - {"name", "role"}
        if extra:
            problems.append(f"lane has unknown keys: {', '.join(sorted(map(str, extra)))}")
        if role is not None and lane.get("role") is not None and role != lane.get("role"):
            problems.append("role is given twice with different values")
        role = lane.get("role", role)
        lane = lane.get("name")
    if not isinstance(lane, str) or not lane.strip():
        problems.append("lane is required (the agent that runs the card, e.g. claude, codex or gemini)")
        lane = ""
    if role is not None and (not isinstance(role, str) or not role.strip()):
        problems.append("role must be text")
        role = None
    return lane.strip(), role.strip() if role else None


def _parse_quota(raw: Any, problems: list[str]) -> Quota:
    if raw is None:
        return Quota()
    if not isinstance(raw, dict):
        problems.append("quota must be a mapping")
        return Quota()
    for key in raw:
        if key not in {"max_minutes", "max_turns", "window_policy"}:
            problems.append(f"quota has an unknown key {key!r}")
    max_minutes = raw.get("max_minutes")
    if max_minutes is not None and (not _is_number(max_minutes) or not math.isfinite(max_minutes) or max_minutes <= 0):
        problems.append("quota.max_minutes must be a positive number")
        max_minutes = None
    max_turns = raw.get("max_turns")
    if max_turns is not None and (not isinstance(max_turns, int) or isinstance(max_turns, bool) or max_turns <= 0):
        problems.append("quota.max_turns must be a positive whole number")
        max_turns = None
    policy = raw.get("window_policy", "normal")
    if policy not in WINDOW_POLICIES:
        problems.append(f"quota.window_policy must be one of: {', '.join(WINDOW_POLICIES)}")
        policy = "normal"
    return Quota(
        max_minutes=float(max_minutes) if max_minutes is not None else None,
        max_turns=max_turns,
        window_policy=policy,
    )


OUTPUT_CHECKS = ("file_exists", "file_matches", "test_report", "screenshot")


def done_paths(raw: Any) -> list[str]:
    """The files a raw ``done_when`` list asks the job to produce: the paths of its
    ``file_exists``, ``file_matches`` (pattern or contains), ``test_report`` and ``screenshot``
    entries. A ``file_matches`` entry with a ``sha256`` pins a file as it is, so it is not an
    output. Entries in any other shape are skipped; ``parse_card`` reports those."""
    paths: list[str] = []
    for item in raw if isinstance(raw, list) else ():
        if not isinstance(item, Mapping) or len(item) != 1:
            continue
        (kind, value), = item.items()
        if kind not in OUTPUT_CHECKS:
            continue
        if isinstance(value, Mapping):
            if kind == "file_matches" and "sha256" in value:
                continue
            value = value.get("path")
        if isinstance(value, str) and value.strip():
            paths.append(value.strip())
    return list(dict.fromkeys(paths))


def _parse_checks(raw: Any, problems: list[str]) -> list[Check]:
    if not isinstance(raw, list) or not raw:
        problems.append("done_when is required and needs at least one evidence check")
        return []
    checks: list[Check] = []
    for index, item in enumerate(raw, start=1):
        where = f"done_when[{index}]"
        if not isinstance(item, dict) or len(item) != 1:
            problems.append(f"{where} must be a single 'kind: value' entry")
            continue
        (kind, value), = item.items()
        if kind not in CHECK_KINDS:
            problems.append(f"{where} unknown check {kind!r}; known checks: {', '.join(CHECK_KINDS)}")
            continue
        spec = _NORMALIZERS[kind](value, where, problems)
        if spec is not None:
            checks.append(Check(kind, spec))
    return checks


def _path_spec(value: Any, where: str, problems: list[str], extra: tuple[str, ...] = ()) -> dict[str, Any] | None:
    if isinstance(value, str):
        value = {"path": value}
    if not isinstance(value, dict):
        problems.append(f"{where} must be a path or a mapping with 'path'")
        return None
    unknown = set(value) - {"path", *extra}
    if unknown:
        problems.append(f"{where} has unknown keys: {', '.join(sorted(map(str, unknown)))}")
        return None
    path = value.get("path")
    if not isinstance(path, str) or not path.strip():
        problems.append(f"{where} needs a 'path'")
        return None
    return {**value, "path": path.strip()}


def _command_spec(value: Any, where: str, problems: list[str]) -> dict[str, Any] | None:
    if isinstance(value, (str, list)):
        value = {"run": value}
    if not isinstance(value, dict):
        problems.append(f"{where} must be a command line, an argument list, or a mapping with 'run'")
        return None
    unknown = set(value) - {"run", "timeout_s"}
    if unknown:
        problems.append(f"{where} has unknown keys: {', '.join(sorted(map(str, unknown)))}")
        return None
    run = value.get("run")
    is_line = isinstance(run, str) and bool(run.strip())
    is_argv = isinstance(run, list) and bool(run) and all(isinstance(part, str) and part for part in run)
    if not (is_line or is_argv):
        problems.append(f"{where} needs 'run': a command line or a list of arguments")
        return None
    timeout = value.get("timeout_s", DEFAULT_COMMAND_TIMEOUT_S)
    if not _is_number(timeout) or timeout <= 0:
        problems.append(f"{where} timeout_s must be a positive number")
        return None
    return {"run": run.strip() if is_line else list(run), "timeout_s": float(timeout)}


def _file_matches_spec(value: Any, where: str, problems: list[str]) -> dict[str, Any] | None:
    spec = _path_spec(value, where, problems, extra=("pattern", "contains", "sha256"))
    if spec is None:
        return None
    given = [key for key in ("pattern", "contains", "sha256") if key in spec]
    if len(given) != 1:
        problems.append(f"{where} needs exactly one of: pattern, contains, sha256")
        return None
    key = given[0]
    if not isinstance(spec[key], str) or not spec[key]:
        problems.append(f"{where} {key} must be text")
        return None
    if key == "pattern":
        try:
            re.compile(spec[key])
        except re.error as exc:
            problems.append(f"{where} pattern is not a valid regular expression: {exc}")
            return None
    if key == "sha256":
        spec[key] = spec[key].strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", spec[key]):
            problems.append(f"{where} sha256 must be 64 hexadecimal characters")
            return None
    return spec


def _test_report_spec(value: Any, where: str, problems: list[str]) -> dict[str, Any] | None:
    spec = _path_spec(value, where, problems, extra=("min_passed", "baseline", "stale_days"))
    if spec is None:
        return None
    min_passed = spec.get("min_passed", 1)
    if not isinstance(min_passed, int) or isinstance(min_passed, bool) or min_passed < 1:
        problems.append(f"{where} min_passed must be a whole number of 1 or more")
        return None
    spec["min_passed"] = min_passed
    if "baseline" in spec:
        if not isinstance(spec["baseline"], str) or not spec["baseline"].strip():
            problems.append(f"{where} baseline must be the path of a baseline file")
            return None
        spec["baseline"] = spec["baseline"].strip()
    if "stale_days" in spec:
        days = spec["stale_days"]
        if "baseline" not in spec:
            problems.append(f"{where} stale_days needs a baseline")
            return None
        if not isinstance(days, int) or isinstance(days, bool) or days < 1:
            problems.append(f"{where} stale_days must be a whole number of 1 or more")
            return None
    return spec


def _diff_paths_spec(value: Any, where: str, problems: list[str]) -> dict[str, Any] | None:
    if isinstance(value, list):
        value = {"allowed": value}
    if not isinstance(value, dict):
        problems.append(f"{where} must be a list of allowed globs or a mapping with 'allowed'")
        return None
    unknown = set(value) - {"allowed", "base"}
    if unknown:
        problems.append(f"{where} has unknown keys: {', '.join(sorted(map(str, unknown)))}")
        return None
    allowed = value.get("allowed")
    if not isinstance(allowed, list) or not allowed or not all(isinstance(glob, str) and glob for glob in allowed):
        problems.append(f"{where} needs 'allowed': a non-empty list of path globs")
        return None
    base = value.get("base")
    if base is not None and (not isinstance(base, str) or not base.strip() or base.startswith("-")):
        problems.append(f"{where} base must be a git revision")
        return None
    return {"allowed": list(allowed), "base": base.strip() if base else None}


_NORMALIZERS = {
    "command": _command_spec,
    "file_exists": _path_spec,
    "file_matches": _file_matches_spec,
    "test_report": _test_report_spec,
    "screenshot": _path_spec,
    "diff_paths": _diff_paths_spec,
}


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)
