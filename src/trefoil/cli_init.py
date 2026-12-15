"""``trefoil init --governor``: write a starter ``trefoil.toml`` from the queue, the hardware
and the agent CLIs found on this machine. Reads ``pueue status --json`` only; it never
releases, pauses or changes a task. The work is in ``trefoil.onboarding``."""

from __future__ import annotations

import os
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from trefoil import onboarding
from trefoil.config import CONFIG_FILE, ConfigError, config_from_dict
from trefoil.exitcodes import EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE
from trefoil.executors.pueue import PueueClient


def register(commands: Any) -> None:
    init = commands.add_parser("init", help="write a starter trefoil.toml (--governor: for an existing pueue queue)")
    init.add_argument("--governor", action="store_true",
                      help="map pueue groups to lanes, suggest hardware limits and list the agent CLIs found")
    init.add_argument("--map", action="append", default=[], metavar="GROUP=LANE",
                      help="map a pueue group to a lane without asking (GROUP=- leaves it ungoverned); repeatable")
    init.add_argument("--pueue", default="pueue", metavar="EXE", help="the pueue executable (default: pueue on PATH)")
    init.add_argument("--output", metavar="FILE",
                      help=f"where to write (default: {CONFIG_FILE} in the project; - prints it); an existing file is never replaced")
    init.set_defaults(handler=_init)


def _init(ctx: Any) -> int:
    args = ctx.args
    if not args.governor:
        ctx.complain("trefoil init: only `trefoil init --governor` is available; the README's first card shows a "
                     "plain trefoil.toml")
        return EXIT_USAGE
    given, problems = onboarding.parse_maps(args.map)
    if problems:
        for problem in problems:
            ctx.complain(f"trefoil: {problem}")
        return EXIT_USAGE
    target = None if args.output == "-" else Path(args.output) if args.output else ctx.config.root / CONFIG_FILE
    if target is not None and target.exists():
        ctx.complain(f"trefoil: {target} already exists and is never replaced; move it away, or write the starter "
                     f"file elsewhere with --output FILE (- prints it)")
        return EXIT_USAGE

    client = PueueClient(args.pueue, run=ctx.services.pueue_run or subprocess.run)
    groups, queue_note = onboarding.read_queue(client)
    reading, hardware_error = None, ""
    try:
        reading = ctx.services.backend(ctx.config).read()
    except Exception as exc:  # a missing library or a failed probe: the file is still written
        hardware_error = f"{type(exc).__name__}: {exc}"
    limits, hardware_note = onboarding.suggest_limits(reading, hardware_error)
    clis = onboarding.find_clis(ctx.services.adapters(ctx.config))
    findings = onboarding.Findings(groups=groups, queue_note=queue_note, clis=clis, limits=limits,
                                   hardware_note=hardware_note, pueue_exe=args.pueue)

    ask = ctx.ask if groups and ctx.interactive() else None
    chosen = onboarding.choose_lanes(groups, given, ask)
    text = onboarding.render_config(findings, chosen)
    problems = _validate(text, ctx.config.root)
    if problems:
        ctx.complain("trefoil: the starter file does not validate (this is a bug in trefoil init):")
        for problem in problems:
            ctx.complain(f"  - {problem}")
        return EXIT_PROBLEMS

    say = ctx.complain if target is None else ctx.say  # keep stdout pure TOML with --output -
    if target is None:
        ctx.say(text.rstrip("\n"))
    else:
        try:
            _write_new(target, text)
        except FileExistsError:
            ctx.complain(f"trefoil: {target} appeared while init ran and was left alone")
            return EXIT_USAGE
        except OSError as exc:
            ctx.complain(f"trefoil: cannot write {target}: {exc}")
            return EXIT_PROBLEMS
        say(f"wrote {target}")
    for line in _summary(findings, chosen):
        say(line)
    return EXIT_OK


def _validate(text: str, root: Path) -> list[str]:
    from trefoil.governor import governor_settings_from_table  # the governor module is large; load it only here

    try:
        data = tomllib.loads(text)
        config = config_from_dict(data, root)
        governor_settings_from_table(data.get("governor", {}), config)
    except tomllib.TOMLDecodeError as exc:
        return [str(exc)]
    except ConfigError as exc:
        return list(exc.problems)
    return []


def _write_new(path: Path, text: str) -> None:
    """Create ``path`` with ``text``; fail if it exists, so a file written meanwhile is kept."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _summary(findings: onboarding.Findings, chosen: dict[str, str | None]) -> list[str]:
    lines = []
    if findings.groups or chosen:
        parts = []
        for group in findings.groups:
            lane = chosen.get(group.name)
            if lane:
                parts.append(f"{group.name} -> {lane}")
            elif group.name in chosen:
                parts.append(f"{group.name} ungoverned")
            elif group.guess:
                parts.append(f"{group.name} ungoverned (guess {group.guess} left commented)")
            else:
                parts.append(f"{group.name} ungoverned")
        parts += [f"{name} -> {lane}" for name, lane in chosen.items()
                  if lane and name not in {group.name for group in findings.groups}]
        lines.append("queue groups: " + ", ".join(parts))
    if findings.queue_note:
        lines.append(f"queue: {findings.queue_note}")
    lines.append("agent CLIs: " + ", ".join(
        f"{cli.command} {'found' if cli.path else 'not found'}" for cli in findings.clis))
    lines.append(f"hardware: {findings.hardware_note}")
    for limit in findings.limits:
        lines.append(f"  {limit.key} = {limit.value}: {limit.why}")
    if not any(chosen.values()):
        lines.append("no group is governed yet: edit [governor.groups] (or run again with --map GROUP=LANE)")
    lines.append("next: trefoil gov shadow --once   (decides and logs; releases nothing)")
    return lines
