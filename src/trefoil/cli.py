"""The ``trefoil`` command line. Thin: parse arguments, call the modules, print."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from trefoil import __version__, doctor
from trefoil.adapters import AgentAdapter, build_adapters
from trefoil.cards import CardError, load_card
from trefoil.config import Config, ConfigError, find_root, load_config
from trefoil.hardware import HardwareBackend, SystemBackend
from trefoil.jobqueue import DONE, FAILED, FINAL_STATES, NEEDS_WORK, QUEUED, RUNNING, Job, JobNotFound, JobQueue
from trefoil.procs import is_alive
from trefoil.runner import Worker
from trefoil.timeutil import Clock, describe_age, to_iso, utcnow

EXIT_OK = 0
EXIT_PROBLEMS = 1
EXIT_USAGE = 2


@dataclass
class Services:
    """Everything the CLI reaches outside the process. Tests swap these for fakes."""

    backend: Callable[[Config], HardwareBackend] = lambda config: SystemBackend()
    adapters: Callable[[Config], Mapping[str, AgentAdapter]] = build_adapters
    clock: Clock = utcnow
    out: TextIO | None = None
    err: TextIO | None = None


class _Context:
    def __init__(self, args: argparse.Namespace, services: Services):
        self.args = args
        self.services = services
        self.out = services.out or sys.stdout
        self.err = services.err or sys.stderr
        self.config = load_config(find_root(explicit=args.project))
        self.queue = JobQueue(self.config.db_path, clock=services.clock)

    def say(self, text: str = "") -> None:
        print(text, file=self.out)

    def complain(self, text: str) -> None:
        print(text, file=self.err)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="trefoil", description="Three AIs, one calm crew.")
    parser.add_argument("--version", action="version", version=f"trefoil {__version__}")
    parser.add_argument("--project", metavar="DIR", help="project root (default: nearest parent with trefoil.toml)")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    submit = commands.add_parser("submit", help="validate task cards and queue them")
    submit.add_argument("cards", nargs="+", metavar="CARD", help="task card file")
    submit.set_defaults(handler=_submit)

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
        print("trefoil: configuration problems:", file=err)
        for problem in exc.problems:
            print(f"  - {problem}", file=err)
        return EXIT_USAGE
    except JobNotFound as exc:
        print(f"trefoil: {exc}", file=err)
        return EXIT_USAGE


# -- submit ---------------------------------------------------------------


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
        loaded.append((path, card, card.role or lane.role))
    if failed:
        ctx.complain("nothing was queued")
        return EXIT_USAGE
    for path, card, role in loaded:
        job = ctx.queue.submit(card, role=role, card_path=_relative(path, ctx.config.root))
        ctx.say(f"queued {job.id}  {card.resource_class}  {card.lane}  {card.goal}")
    return EXIT_OK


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
    if ctx.args.json:
        ctx.say(json.dumps({"jobs": [_job_dict(job) for job in jobs], "limits": _limit_usage(ctx.config, jobs)}, indent=2))
        return EXIT_OK
    if not jobs:
        ctx.say("The queue is empty. Queue a task card with: trefoil submit CARD")
        return EXIT_OK
    open_jobs = [job for job in jobs if job.state not in FINAL_STATES]
    closed = [job for job in jobs if job.state in FINAL_STATES]
    hidden = 0
    if not ctx.args.all and len(closed) > _RECENT_FINISHED:
        hidden = len(closed) - _RECENT_FINISHED
        closed = closed[-_RECENT_FINISHED:]
    rows = [("ID", "STATE", "CLASS", "LANE", "GOAL", "NOTE")]
    for job in closed + open_jobs:
        rows.append((job.id, job.state, job.resource_class, job.lane, _clip(job.card.goal, 40), _note(job, now)))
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
    if job.state == QUEUED:
        return f"held: {job.hold_reason}" if job.hold_reason else "waiting for `trefoil run`"
    if job.state == RUNNING:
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
        log=ctx.say,
    )


def _run(ctx: _Context) -> int:
    if ctx.args.max_jobs is not None and ctx.args.max_jobs < 1:
        ctx.complain("trefoil: --max-jobs must be 1 or more")
        return EXIT_USAGE
    summary = make_worker(ctx).run(watch=ctx.args.watch, max_jobs=ctx.args.max_jobs)
    counts: dict[str, int] = {}
    for state in summary.finished.values():
        counts[state] = counts.get(state, 0) + 1
    if summary.finished:
        ctx.say("Finished: " + ", ".join(f"{count} {state}" for state, count in sorted(counts.items())))
    elif not summary.held:
        ctx.say("Nothing to run: the queue has no waiting jobs.")
    for job_id, reason in summary.held:
        ctx.say(f"still queued {job_id}: {reason or 'not considered yet'}")
    if any(state in (NEEDS_WORK, FAILED) for state in summary.finished.values()):
        return EXIT_PROBLEMS
    return EXIT_OK


# -- doctor -------------------------------------------------------------------


def _doctor(ctx: _Context) -> int:
    report = doctor.collect(ctx.config, ctx.services.backend(ctx.config), ctx.services.adapters(ctx.config), ctx.queue)
    if ctx.args.json:
        ctx.say(json.dumps(report.to_dict(), indent=2))
    else:
        ctx.say(doctor.render(report))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
