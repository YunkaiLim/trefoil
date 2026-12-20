"""Quick cards: turn a short brief into a ready task folder.

``build_task_folder`` writes, into one folder:

* ``TASK.md``: a task card (front matter that ``cards.parse_card`` accepts) whose body
  holds the skill pointers, the brief, why it is wanted, the area's rules, the allowed
  writes, the done criteria, what the seat decides alone and what it asks first, the
  blocker exit (``NEEDS_LEAD.md`` with ``blocked: <why>``), a TIME BOX counted from the
  run's own start, and the owner's hard-limits block (D39);
* ``EFFORT.txt`` and ``EFFORT_REASON.txt``: the tier and why (D37). There is no
  default tier: without an effort function the call fails with "needs effort";
* ``ALLOWED_WRITES.txt``: the area's write globs, the job's own folder first;
* ``DONE_WHEN.txt``: the done criteria as plain lines.

Areas come from ``[quick.areas.<area>]`` in ``trefoil.toml``::

    [quick]
    time_box_minutes = 120              # default for every area
    resource_class = "light"

    [quick.areas.docs]
    allowed_writes = ["docs/**"]        # required; "{folder}" is the task folder
    rules = ["Keep pages short because they are read on phones."]
    done_when = [{ file_exists = "{folder}/REPORT.md" }]   # card checks; default below
    task_type = "docs"
    resource_class = "light"
    time_box_minutes = 60
    skills = ["docs-style"]
    resources = ["slot:browser"]
    seat = "executor"
    why = "New users get stuck on the install page."   # default: the owner asked for it as a quick task
    your_call = "the wording and the order of the steps"  # default: the approach and the order of the work

Before anything is written the brief is checked: a brief that matches one of the owner's
``[policy] hard_limits`` is refused (it is not written for any lane), and the finished
``TASK.md`` is linted (``brieflint``, the rules of ``seats/LINT.md``). A lint error refuses
the folder unless ``force=True``; warnings are returned in ``TaskFolder.lint``.
The default done criteria are: ``DONE.txt`` in the folder exists and does not start
with ``partial:`` (the time-box way to hand in unfinished work), and every change
stays inside the allowed writes.

With ``dry_run=True`` nothing is written and the texts are returned. A folder that
already holds ``DONE.txt`` is refused: a stale marker can make a new round look done.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml

from trefoil import brieflint
from trefoil import skills as skill_lookup
from trefoil.cards import EFFORTS, SEATS, CardError, TaskCard, parse_card
from trefoil.config import RESOURCE_CLASSES, Config, ConfigError, load_extension_table
from trefoil.routing import RoutingPolicy, blocking_limit
from trefoil.seats import ensure_hard_limits, load_seats

TASK_FILE = "TASK.md"
EFFORT_FILE = "EFFORT.txt"
EFFORT_REASON_FILE = "EFFORT_REASON.txt"
ALLOWED_WRITES_FILE = "ALLOWED_WRITES.txt"
DONE_WHEN_FILE = "DONE_WHEN.txt"
DONE_MARKER = "DONE.txt"
DEFAULT_TIME_BOX_MINUTES = 120
DEFAULT_RESOURCE_CLASS = "light"
MAX_GOAL_CHARS = 200
NOT_PARTIAL = r"(?i)\A\s*(?!partial:)\S"  # DONE.txt has content that does not start with 'partial:'
_AREA_KEYS = {"allowed_writes", "rules", "done_when", "task_type", "resource_class", "time_box_minutes", "skills",
              "resources", "seat", "why", "your_call"}
DEFAULT_YOUR_CALL = "the approach, the order of the work and how to check it, inside the allowed writes"
_QUICK_KEYS = {"areas", "time_box_minutes", "resource_class"}
_AREA_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")

EffortFn = Callable[[str, str, str], Any]  # (brief, task_type, lane) -> EffortChoice or (effort, reasons)


class QuickError(ValueError):
    """Raised with every problem found; nothing is written when it is raised."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class AreaTemplate:
    name: str
    allowed_writes: tuple[str, ...]
    rules: tuple[str, ...] = ()
    done_when: tuple[Mapping[str, Any], ...] = ()  # card check entries; () means the default
    task_type: str = ""
    resource_class: str = ""
    time_box_minutes: int | None = None
    skills: tuple[str, ...] = ()
    resources: tuple[str, ...] = ()
    seat: str | None = None
    why: str = ""  # why the area's work is wanted; default: the owner asked for it as a quick task
    your_call: str = ""  # what the seat decides alone; default DEFAULT_YOUR_CALL


@dataclass(frozen=True)
class QuickSettings:
    areas: Mapping[str, AreaTemplate]
    time_box_minutes: int = DEFAULT_TIME_BOX_MINUTES
    resource_class: str = DEFAULT_RESOURCE_CLASS


@dataclass(frozen=True)
class TaskFolder:
    folder: Path
    files: Mapping[str, str]  # file name -> text, in writing order
    card: TaskCard
    dry_run: bool
    written: tuple[Path, ...] = ()  # empty on a dry run
    lint: tuple[str, ...] = ()  # lint warnings (and, with force, errors) of TASK.md, described


def load_settings(raw: Mapping[str, Any]) -> QuickSettings:
    """Validate a raw ``[quick]`` table (or just its ``areas``). Raises ``QuickError``."""
    problems: list[str] = []
    if not isinstance(raw, Mapping):
        raise QuickError(["[quick] must be a table"])
    if "areas" not in raw:
        raw = {"areas": raw}
    for key in raw:
        if key not in _QUICK_KEYS:
            problems.append(f"[quick] unknown key {key!r}")
    box = raw.get("time_box_minutes", DEFAULT_TIME_BOX_MINUTES)
    if type(box) is not int or box <= 0:
        problems.append("[quick] time_box_minutes must be a positive whole number of minutes")
        box = DEFAULT_TIME_BOX_MINUTES
    resource_class = raw.get("resource_class", DEFAULT_RESOURCE_CLASS)
    if resource_class not in RESOURCE_CLASSES:
        problems.append(f"[quick] resource_class must be one of {', '.join(RESOURCE_CLASSES)}")
        resource_class = DEFAULT_RESOURCE_CLASS
    areas_raw = raw.get("areas", {})
    areas: dict[str, AreaTemplate] = {}
    if not isinstance(areas_raw, Mapping):
        problems.append("[quick.areas] must be a table of areas")
        areas_raw = {}
    for name, table in areas_raw.items():
        area = _area_from(str(name), table, problems)
        if area is not None:
            areas[area.name] = area
    if problems:
        raise QuickError(problems)
    return QuickSettings(areas=MappingProxyType(areas), time_box_minutes=box, resource_class=resource_class)


def build_task_folder(
    brief: str,
    area: str,
    lane: str,
    folder: Path,
    config: Config,
    effort_fn: EffortFn | None = None,
    skills: Sequence[str] | None = None,
    templates: Mapping[str, Any] | QuickSettings | None = None,
    *,
    dry_run: bool = False,
    overwrite: bool = False,
    skill_roots: Sequence[Path] | None = None,
    why: str = "",
    force: bool = False,
) -> TaskFolder:
    """Build the files for one quick task and, unless ``dry_run``, write them.

    ``templates`` is the ``[quick]`` table (or its ``areas``) or ``QuickSettings``;
    when None it is read from ``<config.root>/trefoil.toml``. ``effort_fn(brief,
    task_type, lane)`` returns an object with ``effort`` and ``reasons`` (such as
    ``effort.tier``'s ``EffortChoice``) or an ``(effort, reasons)`` pair. ``skills`` are
    skill names resolved in ``skill_roots`` (default: ``[skills] paths``); only their
    paths and one-line descriptions go into the brief. Existing files are refused
    unless ``overwrite``; a ``DONE.txt`` in the folder is always refused. ``why`` says why
    the work is wanted (else the area's ``why``). A brief that crosses a hard limit is
    refused; a lint error in the finished ``TASK.md`` is refused unless ``force``. Raises
    ``QuickError`` listing every problem."""
    problems: list[str] = []
    if isinstance(templates, QuickSettings):
        settings = templates
    else:
        raw = templates if templates is not None else load_extension_table(config.root, "quick")
        try:
            settings = load_settings(raw)
        except QuickError as exc:
            raise QuickError(exc.problems) from None

    text = (brief or "").strip()
    if not text:
        problems.append("the brief is empty")
    template = settings.areas.get(area)
    if template is None:
        known = ", ".join(sorted(settings.areas)) or "none configured in [quick.areas]"
        problems.append(f"unknown area {area!r} (known: {known})")
    if not isinstance(lane, str) or config.lane(lane) is None:
        problems.append(f"unknown lane {lane!r} (lanes: {', '.join(sorted(config.lanes))})")

    folder = Path(folder)
    absolute = folder if folder.is_absolute() else config.root / folder
    shown = _shown(absolute, config.root)
    if shown == ".":
        problems.append("the task folder must be a folder of its own, not the project root")
    if (absolute / DONE_MARKER).exists():
        problems.append(f"{shown}/{DONE_MARKER} already exists: archive it first, or a new round may look done")
    if template is None or problems:
        raise QuickError(problems)
    try:
        seats_settings = load_seats(config)
    except ConfigError as exc:
        raise QuickError(exc.problems) from None
    blocked = blocking_limit(text, RoutingPolicy(hard_limits=seats_settings.hard_limits))
    if blocked is not None:
        raise QuickError([f"{blocked[1]}; quick does not write it for any lane (D39)"])

    task_type = template.task_type or template.name
    effort, effort_reasons = _effort(effort_fn, text, task_type, lane, problems)

    names = list(dict.fromkeys([*template.skills, *(skills or ())]))
    resolved: list[skill_lookup.SkillRef] = []
    if names:
        roots = skill_roots if skill_roots is not None else _skill_roots(config, problems)
        try:
            resolved = skill_lookup.resolve(names, roots)
        except skill_lookup.SkillsError as exc:
            problems.extend(exc.problems)

    allowed = list(dict.fromkeys([f"{shown}/**", *(_fill(glob, shown) for glob in template.allowed_writes)]))
    done_when = [_fill_check(check, shown) for check in template.done_when] or [
        {"file_matches": {"path": f"{shown}/{DONE_MARKER}", "pattern": NOT_PARTIAL}},
        {"diff_paths": allowed},
    ]
    box = template.time_box_minutes or settings.time_box_minutes

    files: dict[str, str] = {}
    lint_notes: tuple[str, ...] = ()
    if not problems:
        meta: dict[str, Any] = {
            "goal": _goal(text),
            "lane": lane,
            "task_type": task_type,
            "resource_class": template.resource_class or settings.resource_class,
            "effort": effort,
            "time_box_minutes": box,
        }
        if template.seat:
            meta["seat"] = template.seat
        if resolved:
            meta["skills"] = [ref.name for ref in resolved]
        if template.resources:
            meta["resources"] = list(template.resources)
        meta["done_when"] = done_when
        front = "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, width=1000).strip() + "\n---\n"
        try:
            checks = parse_card(front, source=f"{shown}/{TASK_FILE}").done_when
        except CardError as exc:
            problems.extend(exc.problems)
        else:
            body_checks = "".join(f"- {check.describe()}\n" for check in checks)
            body = _body(text, template, resolved, allowed, body_checks, box, config.root, why=why.strip())
            task_text = ensure_hard_limits(front + "\n" + body, seats_settings.hard_limits)
            card = parse_card(task_text, source=f"{shown}/{TASK_FILE}")
            seat = template.seat or seats_settings.seat_for(lane)
            issues = brieflint.lint(task_text, None, seats_settings, seat=seat, task_type=task_type, root=config.root,
                                    allowed_writes=allowed, task_folder=shown)
            lint_notes = tuple(issue.describe() for issue in issues)
            if brieflint.has_errors(issues) and not force:
                problems.extend(f"{TASK_FILE} lint {issue.describe()}" for issue in brieflint.errors(issues))
                problems.append("fix the brief or the area, or pass force to write it anyway")
            files = {
                TASK_FILE: task_text,
                EFFORT_FILE: f"{effort}\n",
                EFFORT_REASON_FILE: "".join(f"{reason}\n" for reason in effort_reasons),
                ALLOWED_WRITES_FILE: "".join(f"{glob}\n" for glob in allowed),
                DONE_WHEN_FILE: body_checks,
            }
    if not dry_run and not overwrite:
        for name in files:
            if (absolute / name).exists():
                problems.append(f"{shown}/{name} already exists (pass overwrite to replace it)")
    if problems:
        raise QuickError(problems)

    written: list[Path] = []
    if not dry_run:
        absolute.mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            target = absolute / name
            target.write_text(content, encoding="utf-8", newline="\n")
            written.append(target)
    return TaskFolder(folder=absolute, files=MappingProxyType(files), card=card, dry_run=dry_run, written=tuple(written),
                      lint=lint_notes)


# --- pieces ------------------------------------------------------------------------

def _body(brief: str, template: AreaTemplate, resolved: Sequence[skill_lookup.SkillRef], allowed: list[str],
          checks: str, box: int, root: Path, *, why: str = "") -> str:
    parts: list[str] = []
    section = skill_lookup.prompt_section(resolved, base=root)
    if section:
        parts.append(section.rstrip("\n"))
    parts.append("## Brief\n\n" + brief)
    reason = why or template.why or f"The owner asked for this as a quick task in the {template.name} area."
    parts.append("## Why\n\n" + reason)
    if template.rules:
        parts.append(f"## Area rules ({template.name})\n\n" + "\n".join(f"- {rule}" for rule in template.rules))
    parts.append(
        f"## Allowed writes\n\nWrite only inside these paths (also in {ALLOWED_WRITES_FILE}). "
        "If the work needs another path, stop and say which one and why.\n\n"
        + "\n".join(f"- `{glob}`" for glob in allowed)
    )
    parts.append("## Done when\n\n" + checks.rstrip("\n"))
    parts.append(
        "## Your call\n\n"
        f"You decide: {template.your_call or DEFAULT_YOUR_CALL}.\n"
        "Ask first, through NEEDS_LEAD.md with the evidence and your recommendation: a write outside the allowed "
        "paths, deleting files, or a change to a public interface.\n"
        "If something blocks the task, say so plainly: write NEEDS_LEAD.md starting with `blocked: <why>` and stop "
        "that part rather than working around it."
    )
    parts.append(
        "## Time box\n\n"
        f"TIME BOX: {box} min from this run's start. At the box: save your work and write {DONE_MARKER} "
        "starting with 'partial:' followed by what is left."
    )
    return "\n\n".join(parts) + "\n"


def _effort(effort_fn: EffortFn | None, brief: str, task_type: str, lane: str, problems: list[str]) -> tuple[str, tuple[str, ...]]:
    if effort_fn is None:
        problems.append("needs effort: pass an effort function (for example effort.tier) so the tier and its reason are recorded")
        return "", ()
    result = effort_fn(brief, task_type, lane)
    if hasattr(result, "effort") and hasattr(result, "reasons"):
        effort, reasons = result.effort, result.reasons
    elif isinstance(result, (tuple, list)) and len(result) == 2:
        effort, reasons = result
    else:
        problems.append("needs effort: the effort function must return (effort, reasons)")
        return "", ()
    if isinstance(reasons, str):
        reasons = (reasons,)
    reasons = tuple(str(reason).strip() for reason in (reasons or ()) if str(reason).strip())
    if effort not in EFFORTS:
        problems.append(f"needs effort: the effort function gave {effort!r}, not one of {', '.join(EFFORTS)}")
    if not reasons:
        problems.append("needs effort: the effort function gave no reason (every tier states why)")
    return effort, reasons


def _skill_roots(config: Config, problems: list[str]) -> tuple[Path, ...]:
    try:
        return skill_lookup.roots_from_config(config.root)
    except skill_lookup.SkillsError as exc:
        problems.extend(exc.problems)
        return ()


def _area_from(name: str, table: Any, problems: list[str]) -> AreaTemplate | None:
    where = f"[quick.areas.{name}]"
    if not _AREA_NAME.fullmatch(name):
        problems.append(f"{where} area names use letters, digits, '.', '_' or '-'")
        return None
    if not isinstance(table, Mapping):
        problems.append(f"{where} must be a table")
        return None
    before = len(problems)
    for key in table:
        if key not in _AREA_KEYS:
            problems.append(f"{where} unknown key {key!r}")
    allowed = _text_list(table, "allowed_writes", where, problems)
    if "allowed_writes" not in table or (not allowed and len(problems) == before):
        problems.append(f"{where} allowed_writes is required: a non-empty list of path globs")
    rules = _text_list(table, "rules", where, problems)
    skills = _text_list(table, "skills", where, problems)
    resources = _text_list(table, "resources", where, problems)
    done_when = table.get("done_when", [])
    if not isinstance(done_when, list) or not all(isinstance(item, Mapping) and len(item) == 1 for item in done_when):
        problems.append(f"{where} done_when must be a list of single 'kind = value' checks")
        done_when = []
    task_type = table.get("task_type", "")
    if not isinstance(task_type, str):
        problems.append(f"{where} task_type must be text")
        task_type = ""
    resource_class = table.get("resource_class", "")
    if resource_class and resource_class not in RESOURCE_CLASSES:
        problems.append(f"{where} resource_class must be one of {', '.join(RESOURCE_CLASSES)}")
    box = table.get("time_box_minutes")
    if box is not None and (type(box) is not int or box <= 0):
        problems.append(f"{where} time_box_minutes must be a positive whole number of minutes")
    seat = table.get("seat")
    if seat is not None and seat not in SEATS:
        problems.append(f"{where} seat must be one of {', '.join(SEATS)}")
    texts: dict[str, str] = {}
    for key in ("why", "your_call"):
        value = table.get(key, "")
        if not isinstance(value, str):
            problems.append(f"{where} {key} must be text")
        else:
            texts[key] = " ".join(value.split())
    if len(problems) > before:
        return None
    return AreaTemplate(
        name=name,
        allowed_writes=allowed,
        rules=rules,
        done_when=tuple(dict(item) for item in done_when),
        task_type=task_type.strip(),
        resource_class=resource_class or "",
        time_box_minutes=box,
        skills=skills,
        resources=resources,
        seat=seat,
        why=texts.get("why", ""),
        your_call=texts.get("your_call", ""),
    )


def _text_list(table: Mapping[str, Any], key: str, where: str, problems: list[str]) -> tuple[str, ...]:
    value = table.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        problems.append(f"{where} {key} must be a list of text")
        return ()
    return tuple(item.strip() for item in value)


def _fill(text: str, folder: str) -> str:
    return text.replace("{folder}", folder)


def _fill_check(check: Mapping[str, Any], folder: str) -> dict[str, Any]:
    def fill(value: Any) -> Any:
        if isinstance(value, str):
            return _fill(value, folder)
        if isinstance(value, list):
            return [fill(item) for item in value]
        if isinstance(value, Mapping):
            return {key: fill(item) for key, item in value.items()}
        return value

    return fill(dict(check))


def _goal(brief: str) -> str:
    first = re.split(r"(?<=[.!?])\s+|\n", brief.strip(), maxsplit=1)[0].strip()
    if len(first) > MAX_GOAL_CHARS:
        first = first[: MAX_GOAL_CHARS - 3].rstrip() + "..."
    return first


def _shown(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()
