"""The ``trefoil`` command line. Thin: parse arguments, call the modules, print."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from trefoil import __version__, cli_arena, cli_canary, cli_crew, cli_gate, cli_gov, cli_init, cli_tools
from trefoil import doctor, handoff, hygiene, projectmap
from trefoil.adapters import AgentAdapter, build_adapters
from trefoil.cards import CardError, load_card
from trefoil.config import Config, ConfigError, config_from_dict, find_root, load_config, load_extension_table
from trefoil.crystallizer.registry import RegistryError
from trefoil.exitcodes import EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE
from trefoil.hardware import HardwareBackend, SystemBackend
from trefoil.jobqueue import AWAITING, InvalidTransition, DONE, FAILED, FINAL_STATES, NEEDS_WORK, QUEUED, RUNNING, Job, JobNotFound, JobQueue
from trefoil.procs import is_alive
from trefoil.runner import Worker, lane_usage
from trefoil.timeutil import Clock, describe_age, to_iso, utcnow



@dataclass
class Services:
    """Everything the CLI reaches outside the process. Tests swap these for fakes."""

    backend: Callable[[Config], HardwareBackend] = SystemBackend.from_config
    adapters: Callable[[Config], Mapping[str, AgentAdapter]] = build_adapters
    clock: Clock = utcnow
    out: TextIO | None = None
    err: TextIO | None = None
    confirm: Callable[[str], bool] | None = None  # asks the user a yes/no question
    pueue_run: Callable[..., Any] | None = None  # stands in for subprocess.run in pueue calls (tests: a fake queue)
    sleep: Callable[[float], None] | None = None  # between governor ticks (default: time.sleep)
    ask: Callable[[str], str] | None = None  # reads one line the user types after a prompt (default: input)
    interactive: Callable[[], bool] | None = None  # whether a person is at the terminal (default: stdin is a TTY)
    processes: Callable[[], Sequence[Any]] | None = None  # the process table for memory alerts (default: psutil)
    commit_percent: Callable[[], float | None] | None = None  # system commit charge in percent (default: danger.commit_percent)
    gh_run: Callable[..., Any] | None = None  # stands in for subprocess.run in `gh pr list` ([report] debt_repos)


def _ask_on_terminal(question: str) -> bool:
    try:
        return input(f"{question} [y/N] ").strip().lower() in {"y", "yes"}
    except EOFError:
        return False


def _read_line(prompt: str) -> str:
    try:
        return input(prompt)
    except EOFError:
        return ""


def _stdin_is_a_terminal() -> bool:
    try:
        return bool(sys.stdin is not None and sys.stdin.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def emit(text: str, stream: TextIO) -> None:
    """Print one line to ``stream``. A character the stream's encoding cannot hold (a
    redirected stdout on a Windows code page, for example) is written as an escape instead
    of stopping the command: task text reaches the output, and work was already done."""
    try:
        print(text, file=stream, flush=True)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "ascii"
        print(text.encode(encoding, errors="backslashreplace").decode(encoding, errors="replace"), file=stream, flush=True)


class _Context:
    def __init__(self, args: argparse.Namespace, services: Services):
        self.args = args
        self.services = services
        self.out = services.out or sys.stdout
        self.err = services.err or sys.stderr
        root = find_root(explicit=args.project)
        if args.init and not root.exists():
            try:
                root.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise ConfigError([f"cannot create project {root}: {exc}"]) from exc
        if not root.is_dir():
            raise ConfigError([f"project must be an existing directory: {root} (use --init to create it)"])
        self.config_problems = []
        try:
            self.config = load_config(root)
        except ConfigError as exc:
            if args.command not in ("doctor", "init"):  # both still work with a broken trefoil.toml
                raise
            self.config_problems = exc.problems
            self.config = config_from_dict({}, root, source=root / "trefoil.toml")
        self.queue = JobQueue(self.config.db_path, clock=services.clock)

    def say(self, text: str = "") -> None:
        emit(text, self.out)

    def complain(self, text: str) -> None:
        emit(text, self.err)

    def confirm(self, question: str) -> bool:
        return (self.services.confirm or _ask_on_terminal)(question)

    def ask(self, prompt: str) -> str:
        return (self.services.ask or _read_line)(prompt)

    def interactive(self) -> bool:
        return (self.services.interactive or _stdin_is_a_terminal)()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="trefoil", description="Three AIs, one calm crew.")
    parser.add_argument("--version", action="version", version=f"trefoil {__version__}")
    parser.add_argument("--project", metavar="DIR", help="project root (default: nearest parent with trefoil.toml)")
    parser.add_argument("--init", action="store_true", help="create the project directory if missing")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    submit = commands.add_parser("submit", help="validate task cards and queue them")
    submit.add_argument("cards", nargs="+", metavar="CARD", help="task card file")
    submit.set_defaults(handler=_submit)

    for action in ("cancel", "retry"):
        control = commands.add_parser(action, help=f"{action} a job by id")
        control.add_argument("job")
        control.set_defaults(handler=_control)

    approve = commands.add_parser("approve", help="release a job waiting for lane approval")
    approve.add_argument("job")
    approve.set_defaults(handler=_approve)

    status = commands.add_parser("status", help="show the queue")
    status.add_argument("--json", action="store_true", help="machine-readable output")
    status.add_argument("--all", action="store_true", help="include every finished job, not only recent ones")
    status.set_defaults(handler=_status)

    run = commands.add_parser("run", help="run queued jobs under admission control")
    run.add_argument("--watch", action="store_true", help="keep waiting for new or held jobs instead of exiting")
    run.add_argument("--max-jobs", type=int, metavar="N", help="stop after starting N jobs")
    run.set_defaults(handler=_run)

    doc = commands.add_parser("doctor", help="show hardware readings and which agent CLIs were found")
    doc.add_argument("--json", action="store_true", help="machine-readable output")
    doc.set_defaults(handler=_doctor)

    packets = commands.add_parser("handoff", help="show or check handoff packets")
    packet_commands = packets.add_subparsers(dest="handoff_command", required=True, metavar="ACTION")
    show = packet_commands.add_parser("show", help="print the packet a job left")
    show.add_argument("job", metavar="JOB", help="job id (a unique prefix is enough)")
    show.set_defaults(handler=_handoff_show)
    check = packet_commands.add_parser("check", help="check that a file is a valid handoff packet")
    check.add_argument("file", metavar="FILE")
    check.set_defaults(handler=_handoff_check)

    maps = commands.add_parser("map", help="build and maintain the project map")
    map_commands = maps.add_subparsers(dest="map_command", required=True, metavar="ACTION")
    build = map_commands.add_parser("build", help="add missing sections from a repository scan; existing text is kept")
    build.set_defaults(handler=_map_build)
    map_status = map_commands.add_parser("status", help="list sections whose files changed since they were verified")
    map_status.set_defaults(handler=_map_status)
    cut = map_commands.add_parser("slice", help="print sections by id or layer")
    cut.add_argument("names", nargs="+", metavar="NAME", help="section id or layer name")
    cut.set_defaults(handler=_map_slice)
    verify = map_commands.add_parser("verify", help="mark sections as checked today at the current commit")
    verify.add_argument("names", nargs="*", metavar="NAME", help="section id or layer name")
    verify.add_argument("--all", action="store_true", help="every section")
    verify.set_defaults(handler=_map_verify)

    lint = commands.add_parser("hygiene", help="lint instruction files, skills and workflows")
    lint_commands = lint.add_subparsers(dest="hygiene_command", required=True, metavar="ACTION")
    lint_check = lint_commands.add_parser("check", help="report findings and propose fixes as a diff; writes nothing")
    lint_check.add_argument("--json", action="store_true", help="machine-readable output")
    lint_check.set_defaults(handler=_hygiene_check)
    lint_apply = lint_commands.add_parser("apply", help="show the proposed diff and apply it after you confirm")
    lint_apply.add_argument("--yes", action="store_true", help="apply without asking (you have read the diff)")
    lint_apply.set_defaults(handler=_hygiene_apply)

    cli_tools.register(commands)
    cli_canary.register(commands)
    cli_gov.register(commands)
    cli_gate.register(commands)
    cli_crew.register(commands)
    cli_arena.register(commands)
    cli_init.register(commands)
    return parser


def main(argv: Sequence[str] | None = None, services: Services | None = None) -> int:
    services = services or Services()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse exits on --help and on usage errors
        return int(exc.code or 0)
    err = services.err or sys.stderr
    try:
        context = _Context(args, services)
        return args.handler(context)
    except ConfigError as exc:
        emit("trefoil: configuration problems:", err)
        for problem in exc.problems:
            emit(f"  - {problem}", err)
        return EXIT_USAGE
    except (InvalidTransition, JobNotFound, projectmap.MapError, hygiene.HygieneError, RegistryError) as exc:
        emit(f"trefoil: {exc}", err)
        return EXIT_USAGE


# -- submit ---------------------------------------------------------------


def _control(ctx: _Context) -> int:
    job = ctx.queue.get(ctx.args.job)
    if ctx.args.command == "cancel":
        changed = ctx.queue.cancel(job.id)
    else:
        lane = ctx.config.lane(job.lane)
        if lane is None:
            raise InvalidTransition(f"unknown lane {job.lane}")
        changed = ctx.queue.retry(job.id, lane.requires_approval)
    ctx.say(f"{changed.id} {changed.state} {changed.hold_reason}".strip())
    return EXIT_OK


def _approve(ctx: _Context) -> int:
    job = ctx.queue.approve(ctx.args.job)
    ctx.say(f"approved {job.id} for lane {job.lane}")
    return EXIT_OK


def _submit(ctx: _Context) -> int:
    loaded = []
    failed = False
    for raw in ctx.args.cards:
        path = Path(raw)
        try:
            card = load_card(path)
        except CardError as exc:
            failed = True
            ctx.complain(f"{exc.source}: not a valid task card:")
            for problem in exc.problems:
                ctx.complain(f"  - {problem}")
            continue
        lane = ctx.config.lane(card.lane)
        if lane is None:
            failed = True
            known = ", ".join(sorted(ctx.config.lanes))
            ctx.complain(f"{raw}: unknown lane {card.lane!r} (configured lanes: {known})")
            continue
        problem = _handoff_problem(ctx, path, card)
        if problem:
            failed = True
            ctx.complain(f"{raw}: {problem}")
            continue
        loaded.append((path, card, card.role or lane.role))
    if failed:
        ctx.complain("nothing was queued")
        return EXIT_USAGE
    def identity(card):
        data = card.to_dict()
        data.pop("source", None)
        return json.dumps(data, sort_keys=True)

    seen = {identity(job.card): job.id for job in ctx.queue.list()}
    for path, card, role in loaded:
        key = identity(card)
        if key in seen:
            ctx.complain(f"warning: identical card already submitted as {seen[key]} ({path})")
        job = ctx.queue.submit(card, role=role, card_path=_relative(path, ctx.config.root),
                               requires_approval=ctx.config.lane(card.lane).requires_approval)
        seen[key] = job.id
        ctx.say(f"{job.state} {job.id}  {card.resource_class}  {card.lane}  {card.goal}")
    return EXIT_OK


def _handoff_problem(ctx: _Context, path: Path, card) -> str:
    """Why this card's ``handoff_to`` cannot work, or ''. Found now, not after the job has run."""
    seen = {path.resolve()}
    current_path, current = path, card
    while current.handoff_to:
        following = handoff.resolve_next_card(ctx.config.root, str(current_path.resolve()), current.handoff_to)
        if following.resolve() in seen:
            return f"handoff_to forms a loop through {following}"
        seen.add(following.resolve())
        try:
            current = load_card(following)
        except CardError as exc:
            return f"handoff_to {current.handoff_to!r} is not a valid task card: " + "; ".join(exc.problems)
        if ctx.config.lane(current.lane) is None:
            return f"handoff_to {following}: unknown lane {current.lane!r}"
        current_path = following
    return ""


def _relative(path: Path, root: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(root).as_posix()
    except ValueError:
        return str(resolved)


# -- status ---------------------------------------------------------------

_RECENT_FINISHED = 10


def _status(ctx: _Context) -> int:
    jobs = ctx.queue.list() if ctx.config.db_path.exists() else []
    now = ctx.services.clock()
    holds = ctx.queue.holds() if jobs else {}
    states = ctx.queue.inspect_usage(lambda f: lane_usage(ctx.config, f, now, {})) if any(
        lane.quota for lane in ctx.config.lanes.values()) else {}
    quotas = {k: {"remaining_minutes": v.remaining_minutes, "reset": to_iso(v.window_end)}
              for k, v in states.items()}
    if ctx.args.json:
        ctx.say(json.dumps({"quotas": quotas, "holds": {k: to_iso(v) for k, v in holds.items()}, "jobs": [_job_dict(job) for job in jobs], "limits": _limit_usage(ctx.config, jobs)}, indent=2))
        return EXIT_OK
    for name, state in states.items():
        ctx.say(f"lane {name}: {state.remaining_minutes:g} of {state.budget_minutes:g} min left "
                f"(resets {state.window_end.isoformat(timespec='minutes')})")
    for lane, until in holds.items():
        ctx.say(f"lane {lane} out until {until:%H:%M} UTC")
    if not jobs:
        ctx.say("The queue is empty. Queue a task card with: trefoil submit CARD")
        return EXIT_OK
    open_jobs = [job for job in jobs if job.state not in FINAL_STATES]
    closed = [job for job in jobs if job.state in FINAL_STATES]
    hidden = 0
    if not ctx.args.all and len(closed) > _RECENT_FINISHED:
        hidden = len(closed) - _RECENT_FINISHED
        closed = closed[-_RECENT_FINISHED:]
    handed_to = {job.handoff_from: job.id for job in jobs if job.handoff_from}
    rows = [("ID", "STATE", "CLASS", "LANE", "GOAL", "NOTE")]
    for job in closed + open_jobs:
        note = _note(job, now)
        if job.id in handed_to:
            note += f"; handed off to {handed_to[job.id]}"
        elif job.handoff_from and job.state == QUEUED and not job.hold_reason:
            note += f"; continues {job.handoff_from}"
        rows.append((job.id, job.state, job.resource_class, job.lane, _clip(job.card.goal, 40), note))
    widths = [max(len(row[column]) for row in rows) for column in range(5)]
    for row in rows:
        ctx.say("  ".join(cell.ljust(width) for cell, width in zip(row[:5], widths)) + "  " + row[5])
    if hidden:
        ctx.say(f"({hidden} older finished job(s) not shown; use --all)")
    usage = _limit_usage(ctx.config, jobs)
    ctx.say("")
    ctx.say("Running: " + ", ".join(f"{name} {used['running']}/{used['limit']}" for name, used in usage.items()))
    return EXIT_OK


def _note(job: Job, now) -> str:
    if job.state == AWAITING:
        return f"trefoil approve {job.id}"
    if job.state == QUEUED:
        return f"held: {job.hold_reason}" if job.hold_reason else "waiting for `trefoil run`"
    if job.state == RUNNING:
        if job.hold_reason:
            return job.hold_reason
        age = describe_age((now - job.started_at).total_seconds()) if job.started_at else "?"
        if not is_alive(job.worker):
            if job.child is not None and is_alive(job.child):
                return f"orphaned: worker gone, agent process {job.child.pid} still running (slot kept)"
            return "worker gone; will be re-queued by the next `trefoil run`"
        return f"started {age} ago (attempt {job.attempts})"
    if job.state == NEEDS_WORK:
        failing = [item for item in (job.evidence or []) if not item.get("passed")]
        return f"{len(failing)} of {len(job.evidence or [])} checks failed: " + "; ".join(
            _clip(f"{item['description']} ({_first_line(item['detail'])})", 90) for item in failing[:2]
        )
    if job.state == FAILED:
        return _clip(_first_line((job.result or {}).get("error", "")) or "failed", 110)
    if job.state == DONE:
        return f"all {len(job.evidence or [])} checks passed"
    return ""


def _limit_usage(config: Config, jobs: Sequence[Job]) -> dict[str, dict[str, int]]:
    usage = {name: {"running": 0, "limit": limit} for name, limit in config.limits.items()}
    for job in jobs:
        if job.state == RUNNING and job.resource_class in usage:
            usage[job.resource_class]["running"] += 1
    return usage


def _job_dict(job: Job) -> dict:
    return {
        "id": job.id,
        "state": job.state,
        "goal": job.card.goal,
        "priority": job.card.priority,
        "lane": job.lane,
        "role": job.role,
        "task_type": job.task_type,
        "resource_class": job.resource_class,
        "hold_reason": job.hold_reason,
        "attempts": job.attempts,
        "card": job.card_path,
        "submitted_at": to_iso(job.submitted_at),
        "started_at": to_iso(job.started_at) if job.started_at else None,
        "finished_at": to_iso(job.finished_at) if job.finished_at else None,
        "handoff_from": job.handoff_from,
        "result": job.result,
        "evidence": job.evidence,
    }


def _clip(text: str, width: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 3] + "..."


def _first_line(text: str) -> str:
    return text.strip().splitlines()[0] if text.strip() else ""


# -- run --------------------------------------------------------------------


def make_worker(ctx: _Context) -> Worker:
    return Worker(
        config=ctx.config,
        queue=ctx.queue,
        backend=ctx.services.backend(ctx.config),
        adapters=ctx.services.adapters(ctx.config),
        clock=ctx.services.clock,
        log=lambda line: _log(ctx, line),
    )


def _log(ctx, message):
    for line in message.splitlines():
        ctx.say(f"[{to_iso(ctx.services.clock())}] {line}")


def _run(ctx: _Context) -> int:
    if ctx.args.max_jobs is not None and ctx.args.max_jobs < 1:
        ctx.complain("trefoil: --max-jobs must be 1 or more")
        return EXIT_USAGE
    summary = make_worker(ctx).run(watch=ctx.args.watch, max_jobs=ctx.args.max_jobs)
    counts: dict[str, int] = {}
    for state in summary.finished.values():
        counts[state] = counts.get(state, 0) + 1
    if summary.finished:
        _log(ctx, "Finished: " + ", ".join(f"{count} {state}" for state, count in sorted(counts.items())))
    elif not summary.held and not summary.orphans:
        _log(ctx, "Nothing to run: the queue has no waiting jobs.")
    if summary.orphans:
        _log(ctx, "1 job still running as an orphan" if summary.orphans == 1
             else f"{summary.orphans} jobs still running as orphans")
    for job_id, reason in summary.held:
        _log(ctx, f"still queued {job_id}: {reason or 'not considered yet'}")
    if any(state in (NEEDS_WORK, FAILED) for state in summary.finished.values()):
        return EXIT_PROBLEMS
    return 3 if summary.held and not summary.started else EXIT_OK


# -- doctor -------------------------------------------------------------------


def extension_problems(config: Config) -> list[str]:
    """Every problem the tables outside the core (``[governor]``, ``[report]``, ``[guards]``
    and the others) have, each read by the loader of the module that owns it, as the command
    that uses it would read it. ``trefoil.toml`` is read only; nothing is written."""
    from trefoil import (channel, entropy, feedback, guards, lookcheck, methods, planner, power, quick, reclaim,
                         report, routing, scoring, seats, skills)
    from trefoil.arena.store import ArenaSettings
    from trefoil.canary.analyzer import CanarySettings
    from trefoil.crystallizer.settings import CrystallizerSettings
    from trefoil.effort import load_rules
    from trefoil.governor import load_governor_settings
    from trefoil.locks import load_lock_specs
    from trefoil.resources import load_resource_settings

    root = config.root
    checks: tuple[tuple[str, Callable[[], object]], ...] = (
        ("governor", lambda: load_governor_settings(config)),
        ("report", lambda: report.load_settings(root)),
        ("resources", lambda: (load_resource_settings(config), load_lock_specs(config))),
        ("effort", lambda: (load_rules(root), planner.load_settings(root))),
        ("guards", lambda: guards.load_guards(root, config)),
        ("seats", lambda: seats.load_seats(config)),
        ("routing", lambda: routing.load_policy(config)),
        ("methods", lambda: methods.load_methods(root)),
        ("skills", lambda: skills.roots_from_config(root)),
        ("quick", lambda: quick.load_settings(load_extension_table(root, "quick"))),
        ("power", lambda: power.load_max_hours(root)),
        ("reclaim", lambda: reclaim.load_settings(config)),
        ("channel", lambda: channel.load_settings(config)),
        ("scoring", lambda: scoring.load_settings(config)),
        ("feedback", lambda: feedback.load_settings(config)),
        ("entropy", lambda: (entropy.load_settings(config), lookcheck.load_settings(config))),
        ("hygiene", lambda: hygiene.HygieneSettings.from_table(load_extension_table(root, "hygiene"))),
        ("map", lambda: projectmap.MapSettings.from_table(load_extension_table(root, "map"))),
        ("crystallizer", lambda: CrystallizerSettings.from_table(load_extension_table(root, "crystallizer"))),
        ("canary", lambda: CanarySettings.from_table(load_extension_table(root, "canary"))),
        ("arena", lambda: ArenaSettings.from_table(load_extension_table(root, "arena"))),
    )
    problems: list[str] = []
    for name, check in checks:
        try:
            check()
        except Exception as exc:  # noqa: BLE001 - doctor reports every table's problem and goes on
            found = [str(problem) for problem in getattr(exc, "problems", None) or ()] or [
                str(exc) if isinstance(exc, ValueError) else f"{type(exc).__name__}: {exc}"]
            problems.extend(problem if problem.startswith("[") else f"[{name}] {problem}" for problem in found)
    return list(dict.fromkeys(problems))


def _doctor(ctx: _Context) -> int:
    # the core tables first; with those broken, the extension tables would be read against defaults
    problems = list(ctx.config_problems) or extension_problems(ctx.config)
    report = doctor.collect(ctx.config, ctx.services.backend(ctx.config), ctx.services.adapters(ctx.config), ctx.queue,
                            cli_gov.governed_queue(ctx))
    if ctx.args.json:
        ctx.say(json.dumps({**report.to_dict(), "config_errors": problems}, indent=2))
    else:
        ctx.say(doctor.render(report))
    if problems:
        ctx.complain("trefoil: configuration problems (doctor used defaults)" if ctx.config_problems else
                     "trefoil: configuration problems in the tables these commands read")
        for problem in problems:
            ctx.complain(f"  - {problem}")
        return EXIT_USAGE
    return EXIT_OK


# -- handoff ----------------------------------------------------------------------


def _handoff_show(ctx: _Context) -> int:
    job = ctx.queue.get(ctx.args.job)
    path = handoff.packet_path(ctx.config.job_dir(job.id))
    if not path.is_file():
        ctx.complain(f"trefoil: job {job.id} ({job.state}) has no handoff packet yet; one is written when a job finishes")
        return EXIT_PROBLEMS
    ctx.say(path.read_text(encoding="utf-8").rstrip("\n"))
    return EXIT_OK


def _handoff_check(ctx: _Context) -> int:
    try:
        packet = handoff.read_packet(Path(ctx.args.file))
    except handoff.PacketError as exc:
        ctx.complain(f"{exc.source}: not a valid handoff packet:")
        for problem in exc.problems:
            ctx.complain(f"  - {problem}")
        return EXIT_PROBLEMS
    ctx.say(f"valid handoff packet: job {packet.job} ({packet.state}), lane {packet.lane}, role {packet.role}")
    return EXIT_OK


# -- map ---------------------------------------------------------------------------


def _map_settings(ctx: _Context) -> projectmap.MapSettings:
    return projectmap.MapSettings.from_table(load_extension_table(ctx.config.root, "map"))


def _require_map(ctx: _Context, settings: projectmap.MapSettings) -> projectmap.ProjectMap:
    project_map = projectmap.load_map(ctx.config.root, settings)
    if project_map is None:
        raise projectmap.MapError(f"no project map at {settings.path}; create one with: trefoil map build")
    return project_map


def _map_build(ctx: _Context) -> int:
    settings = _map_settings(ctx)
    project_map, added = projectmap.build(ctx.config.root, settings, ctx.services.clock().date())
    if not added:
        ctx.say(f"{settings.path} already has every section the scan suggests; nothing was changed")
        return EXIT_OK
    projectmap.save_map(ctx.config.root, settings, project_map)
    ctx.say(f"wrote {settings.path}: added {len(added)} section(s): " + ", ".join(added))
    ctx.say("The new sections are a file listing. Add the parts only a person knows, then run: trefoil map verify")
    return EXIT_OK


def _map_status(ctx: _Context) -> int:
    settings = _map_settings(ctx)
    results = projectmap.status(ctx.config.root, _require_map(ctx, settings), settings.path)
    width = max((len(item.section.id) for item in results), default=2)
    for item in results:
        verified = item.section.verified or "never"
        ctx.say(f"{item.section.id:<{width}}  {item.state:<7}  verified {verified}  {item.detail}")
    stale = [item for item in results if item.state != "fresh"]
    if stale:
        ctx.say(f"{len(stale)} section(s) need a look. After checking one, run: trefoil map verify ID")
        return EXIT_PROBLEMS
    return EXIT_OK


def _map_slice(ctx: _Context) -> int:
    settings = _map_settings(ctx)
    chosen, missing = _require_map(ctx, settings).select(ctx.args.names)
    if missing:
        ctx.complain("trefoil: no such section or layer: " + ", ".join(missing))
        return EXIT_USAGE
    ctx.say(projectmap.slice_text(chosen))
    return EXIT_OK


def _map_verify(ctx: _Context) -> int:
    settings = _map_settings(ctx)
    project_map = _require_map(ctx, settings)
    if ctx.args.all == bool(ctx.args.names):
        ctx.complain("trefoil: name the sections you checked, or pass --all")
        return EXIT_USAGE
    names = [section.id for section in project_map.sections] if ctx.args.all else ctx.args.names
    updated, ids = projectmap.verify(ctx.config.root, project_map, names, ctx.services.clock().date())
    projectmap.save_map(ctx.config.root, settings, updated)
    ctx.say("marked as verified today: " + ", ".join(ids) if ids else "empty placeholder, left unverified")
    return EXIT_OK


# -- hygiene -----------------------------------------------------------------------


def _hygiene_report(ctx: _Context) -> hygiene.Report:
    settings = hygiene.HygieneSettings.from_table(load_extension_table(ctx.config.root, "hygiene"))
    return hygiene.check(ctx.config.root, settings)


def _hygiene_check(ctx: _Context) -> int:
    report = _hygiene_report(ctx)
    ctx.say(report.to_json() if ctx.args.json else hygiene.render(report))
    return EXIT_PROBLEMS if report.findings else EXIT_OK


def _hygiene_apply(ctx: _Context) -> int:
    report = _hygiene_report(ctx)
    if not report.fixes:
        ctx.say("Nothing to apply: the check proposes no changes.")
        return EXIT_OK
    ctx.say(report.diff.rstrip("\n"))
    if not ctx.args.yes:
        confirm = ctx.services.confirm or _ask_on_terminal
        if not confirm(f"Apply these changes to {len(report.fixes)} file(s)?"):
            ctx.say("Nothing was changed.")
            return EXIT_OK
    written = hygiene.apply(ctx.config.root, report)
    ctx.say("updated: " + ", ".join(written))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
