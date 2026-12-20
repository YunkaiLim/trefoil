"""Commands for governor mode and the v1.1 modules: ``gov``, ``quick``, ``guards``, ``lint``,
``report``, ``power``, ``route``, ``method`` and ``skills``. Kept out of ``cli.py`` to keep it
readable. Every command reads ``trefoil.toml``; only ``gov run`` sends release commands to
the external queue, and none pauses, kills or restarts a task (D35)."""

from __future__ import annotations

import functools
import json
import math
import re
import secrets
import sqlite3
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from trefoil import agreement, brieflint, danger, debt, diskwatch, groupwatch, guards, methods, ownerwords, planner, quick, report, routing, skills
from trefoil.config import ConfigError, load_extension_table
from trefoil.effort import load_rules
from trefoil.exitcodes import EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE
from trefoil.executors.pueue import DONE, PAUSED, PueueError
from trefoil.doctor import GovernedQueue
from trefoil.governor import (
    LOG_FILE, MODES, RELEASE, SHADOW, Governor, GovernorSettings, TickResult, counted_demands, find_folder,
    load_governor_settings, make_client, reason_key,
)
from trefoil.governor import profile as profile_task
from trefoil.hardware.history import HardwareHistory, RecordingBackend, history_path
from trefoil.pausewatch import EVENTS as PAUSE_EVENTS
from trefoil.power import CONFIRM_PHRASE, FullPower, PowerError, load_max_hours, parse_until
from trefoil.seats import SeatError, split_front_matter
from trefoil.timeutil import from_iso, to_iso, utcnow
from trefoil.wiring import ALLOWED_WRITES_FILE, build_governor, compose_report, effort_chooser, paused_runs, read_decision_log

REPORT_STATE = "report_state.json"  # when the last report was made, in the state directory
_ERRORS = (guards.GuardError, quick.QuickError, PowerError, methods.MethodsError, skills.SkillsError,
           report.ReportError, SeatError, PueueError)


def _problems(handler: Callable[[Any], int]) -> Callable[[Any], int]:
    """Print a module's own error (each problem on a line) instead of a traceback."""

    @functools.wraps(handler)
    def wrapped(ctx: Any) -> int:
        try:
            return handler(ctx)
        except _ERRORS as exc:
            problems = getattr(exc, "problems", None) or [str(exc)]
            ctx.complain("trefoil: " + (problems[0] if len(problems) == 1 else "problems:"))
            if len(problems) > 1:
                for problem in problems:
                    ctx.complain(f"  - {problem}")
            return EXIT_PROBLEMS if isinstance(exc, (guards.GuardError, PueueError)) else EXIT_USAGE

    return wrapped


def register(commands: Any) -> None:
    gov = commands.add_parser("gov", help="govern an external queue (pueue): shadow, run, status, explain")
    actions = gov.add_subparsers(dest="gov_command", required=True, metavar="ACTION")
    status = actions.add_parser("status", help="the last decision for each task, lane holds and full power")
    status.add_argument("--limit", type=int, default=40, metavar="N", help="tasks to show (default 40)")
    status.add_argument("--json", action="store_true", help="machine-readable output")
    status.add_argument("--html", metavar="FILE", help="write a self-contained status page to FILE (- for stdout)")
    status.add_argument("--hours", type=float, default=6.0, metavar="H", help="hours of hardware trend on the page (default 6)")
    status.add_argument("--utc", action="store_true", help="show the page's times in UTC (default: this computer's zone)")
    status.set_defaults(handler=_gov_status)
    for mode, text in (("shadow", "decide and log, release nothing"), ("run", "decide, log and release through the queue")):
        loop = actions.add_parser(mode, help=text)
        loop.add_argument("--once", action="store_true", help="one tick, then exit")
        loop.add_argument("--interval", type=float, default=30.0, metavar="S", help="seconds between ticks (default 30)")
        loop.add_argument("--ticks", type=int, metavar="N", help="stop after N ticks")
        loop.set_defaults(handler=_gov_loop, gov_mode=mode)
    explain = actions.add_parser("explain", help="why a task is released, held or skipped right now; writes nothing")
    explain.add_argument("task", type=int, metavar="TASK_ID")
    explain.add_argument("--mode", choices=MODES, help="whose scaled lane caps to decide with (default: the mode of "
                                                       "the newest decision-log line, else shadow)")
    explain.set_defaults(handler=_gov_explain)
    agree = actions.add_parser(
        "agreement", help="compare shadow decisions with what the queue really started (the takeover gate); "
                          "exit 0 only when ready")
    agree.add_argument("--since", metavar="T", help="an ISO time with an offset, or a span back such as 24h or 90m "
                                                    "(default: the whole decision log)")
    agree.add_argument("--window-min", type=float, default=agreement.DEFAULT_WINDOW_MINUTES, metavar="N",
                       help="minutes a shadow release may wait for the real start (default 10)")
    agree.add_argument("--tick-s", type=float, metavar="S", help="shadow's tick interval (default: measured from the log)")
    agree.add_argument("--json", action="store_true", help="machine-readable output")
    agree.set_defaults(handler=_gov_agreement)

    quick_cmd = commands.add_parser("quick", help="turn a short brief into a ready task folder")
    quick_cmd.add_argument("brief", metavar="BRIEF", help="the brief, or a file that holds it")
    quick_cmd.add_argument("--area", required=True, help="an area of [quick.areas]")
    quick_cmd.add_argument("--lane", required=True, help="the lane that will run it")
    quick_cmd.add_argument("--dir", required=True, dest="folder", metavar="DIR", help="the task folder to write")
    quick_cmd.add_argument("--skill", action="append", default=[], metavar="NAME", help="a skill to point to (repeatable)")
    quick_cmd.add_argument("--dry-run", action="store_true", help="print the files instead of writing them")
    quick_cmd.add_argument("--overwrite", action="store_true", help="replace files that exist (never DONE.txt)")
    quick_cmd.add_argument("--why", default="", help="why the work is wanted (default: the area's why)")
    quick_cmd.add_argument("--force", action="store_true", help="write the folder even when TASK.md has lint errors")
    quick_cmd.set_defaults(handler=_quick)

    guard_cmd = commands.add_parser("guards", help="list, test and accept guards")
    guard_actions = guard_cmd.add_subparsers(dest="guards_command", required=True, metavar="ACTION")
    listing = guard_actions.add_parser("list", help="every guard in force: name, action, source and what it checks")
    listing.add_argument("--json", action="store_true", help="machine-readable output")
    listing.set_defaults(handler=_guards_list)
    test = guard_actions.add_parser("test", help="run every guard's own pass and fail examples")
    test.set_defaults(handler=_guards_test)
    proposals = guard_actions.add_parser("proposals", help="draft guards written from repeated unknown failures")
    proposals.set_defaults(handler=_guards_proposals)
    accept = guard_actions.add_parser("accept", help="move a proposal into trefoil.toml once its examples pass")
    accept.add_argument("name", metavar="NAME")
    accept.set_defaults(handler=_guards_accept)

    lint = commands.add_parser("lint", help="lint a brief before it is submitted")
    lint.add_argument("file", metavar="BRIEF_FILE")
    lint.add_argument("--folder", metavar="DIR", help="where the brief's paths resolve (default: the project root)")
    lint.add_argument("--seat", help="the seat the brief is for (default: its front matter)")
    lint.add_argument("--task-type", help="the task type (default: its front matter)")
    lint.add_argument("--json", action="store_true", help="machine-readable output")
    lint.set_defaults(handler=_lint)

    seal = commands.add_parser("seal", help="seal the owner's request word for word, so every release can check it (D49)")
    seal.add_argument("request", metavar="REQUEST", nargs="?", help="the owner's words, or a file that holds them")
    seal.add_argument("--note", default="", help="a short note kept with the seal (where the request came from)")
    seal.add_argument("--list", action="store_true", help="list the sealed requests")
    seal.set_defaults(handler=_seal)

    owner_report = commands.add_parser("report", help="a short report: finished, held, failed, idle lanes, quota, suggestions")
    owner_report.add_argument("--since", metavar="TIME", help="ISO time with an offset (default: the last report; "
                              "with none, the last [report] first_window_hours)")
    owner_report.add_argument("--all", action="store_true", help="everything on record")
    owner_report.add_argument("--json", action="store_true", help="print the data instead of the Markdown")
    owner_report.add_argument("--no-deliver", action="store_true", help="print only: write no file and run no hook")
    owner_report.set_defaults(handler=_report)

    power = commands.add_parser("power", help="full power: every lane at its top allowed tier, after a typed confirmation")
    power_actions = power.add_subparsers(dest="power_command", required=True, metavar="ACTION")
    full = power_actions.add_parser(
        "full", help="turn full power on until a time; asks the owner, at an interactive terminal, to type a one-time "
                     "confirmation")
    full.add_argument("--until", required=True, help="a duration such as 2h or 90m, or an ISO time with an offset "
                                                     "(at most [power] max_hours ahead, default 24)")
    full.set_defaults(handler=_power_full)
    off = power_actions.add_parser("off", help="turn full power off now")
    off.set_defaults(handler=_power_off)
    power_status = power_actions.add_parser("status", help="whether full power is on, and until when")
    power_status.add_argument("--json", action="store_true", help="machine-readable output")
    power_status.set_defaults(handler=_power_status)

    route = commands.add_parser("route", help="explain routing between lanes")
    route_actions = route.add_subparsers(dest="route_command", required=True, metavar="ACTION")
    route_explain = route_actions.add_parser("explain", help="which lane gets work of a category next, and why")
    route_explain.add_argument("category", metavar="CATEGORY")
    route_explain.add_argument("--card", default="", help="a card or task folder, to leave out lanes that declined it")
    route_explain.add_argument("--text", default="", help="the card's text, checked against the hard limits")
    route_explain.set_defaults(handler=_route_explain)

    method = commands.add_parser("method", help="choose a production method from measured hardware")
    method_actions = method.add_subparsers(dest="method_command", required=True, metavar="ACTION")
    suggest = method_actions.add_parser("suggest", help="score the methods for a 3D asset or a video")
    suggest.add_argument("kind", choices=methods.KINDS)
    suggest.add_argument("--need", action="append", default=[], metavar="KEY=VALUE",
                         help=f"repeatable; keys: {', '.join(methods.NEED_KEYS)}")
    suggest.add_argument("--json", action="store_true", help="machine-readable output")
    suggest.set_defaults(handler=_method_suggest)

    skill = commands.add_parser("skills", help="find skill files that fit a brief")
    skill_actions = skill.add_subparsers(dest="skills_command", required=True, metavar="ACTION")
    skill_suggest = skill_actions.add_parser("suggest", help="skills ranked by overlap with a brief")
    skill_suggest.add_argument("brief", metavar="BRIEF", help="the brief, or a file that holds it")
    skill_suggest.add_argument("--top", type=int, default=5, metavar="N")
    skill_suggest.set_defaults(handler=_skills_suggest)


# -- gov -------------------------------------------------------------------------------------


def governed_queue(ctx: Any) -> GovernedQueue | None:
    """For ``trefoil doctor``: the governed groups, the external queue's tasks and the decision
    log. ``None`` when no group is governed (doctor then never calls the queue). Doctor must
    work with a broken setup, so every problem becomes the report's error line."""
    try:
        settings = load_governor_settings(ctx.config)
    except Exception:  # noqa: BLE001 - doctor lists the problems itself (cli.extension_problems) and exits 2
        groups = _raw_groups(ctx.config)
        return GovernedQueue(groups, config_error="[governor] has configuration problems (listed after this "
                                                  "report); the external queue was not read") if groups else None
    if not settings.groups:
        return None
    seals, _ = ownerwords.load_seals(ctx.config.state_dir)
    note = ownerwords.until_sealed_note(settings.unset_holds, bool(seals))  # which checks note until sealed (D74)
    notes = (note,) if note else ()
    try:
        tasks, states = make_client(ctx.config, settings, run=ctx.services.pueue_run or subprocess.run).read()
    except Exception as exc:  # noqa: BLE001 - pueue missing, not running, or an unreadable status
        return GovernedQueue(settings.groups, error=str(exc), notes=notes)
    return GovernedQueue(settings.groups, tasks, read_decision_log(ctx.config.state_dir / LOG_FILE), notes=notes,
                         group_states=states, groups_paused=settings.groups_paused, now=ctx.services.clock())


def _raw_groups(config: Any) -> dict[str, str]:
    """``[governor.groups]`` as written, for doctor when the rest of ``[governor]`` is broken."""
    try:
        raw = load_extension_table(config.root, "governor").get("groups")
    except ConfigError:
        return {}
    return {str(group): str(lane) for group, lane in raw.items()} if isinstance(raw, Mapping) else {}


def _governor(ctx: Any, record: bool = True) -> Governor:
    backend = ctx.services.backend(ctx.config)
    if record:  # keep the readings for the status page's hardware trend (gov status --html)
        backend = RecordingBackend(backend, HardwareHistory(history_path(ctx.config.state_dir), clock=ctx.services.clock))
    governor = build_governor(
        ctx.config,
        backend=backend,
        clock=ctx.services.clock,
        queue=ctx.queue,
        run=ctx.services.pueue_run or subprocess.run,
        record=record,
    )
    governor.commit_percent = ctx.services.commit_percent  # the idle check reads the same danger lines as the alert
    return governor


@_problems
def _gov_loop(ctx: Any) -> int:
    args = ctx.args
    if not _positive(args.interval, MAX_INTERVAL_S) or (args.ticks is not None and args.ticks < 1):
        ctx.complain(f"trefoil: --interval must be a number of seconds above 0 and at most {MAX_INTERVAL_S:g}, "
                     f"and --ticks at least 1")
        return EXIT_USAGE
    mode = args.gov_mode
    governor = _governor(ctx)
    power = FullPower(ctx.config.state_dir, load_rules(ctx.config.root), ctx.services.clock)
    report_settings = governor.report_settings
    sleep = ctx.services.sleep or time.sleep
    shown: dict[int, tuple[Any, ...]] = {}
    failed = False
    count = 0
    next_report = None
    watch = (danger.DangerWatch(report_settings.danger, ctx.config.state_dir / danger.STATE_FILE)
             if report_settings.danger.enabled else None)
    if not governor.settings.groups:
        ctx.complain("trefoil: no governed groups: map queue groups to lanes in [governor.groups]")
        return EXIT_USAGE
    try:
        while True:
            try:
                ended = power.sweep()
            except OSError as exc:  # the state directory is unwritable: the tick still runs
                failed = True
                _log(ctx, f"error: cannot record the end of full power: {exc}")
            else:
                if ended is not None:
                    _log(ctx, f"full power ended at {to_iso(ended.until)}")
            result = governor.tick(mode)
            _print_tick(ctx, result, shown)
            failed = failed or bool(result.errors)
            if result.idle and mode != SHADOW and report_settings.hook:
                try:
                    delivery = report.deliver_idle(result.idle, ctx.config.root, report_settings)
                except OSError as exc:
                    failed = True
                    _log(ctx, f"error: the idle report could not be written: {exc}")
                else:
                    if not delivery.ok:
                        failed = True
                        _log(ctx, f"error: {delivery.note}")
            if result.owed and mode != SHADOW and report_settings.hook:
                try:
                    delivery = report.deliver_debt(result.owed, result.at, ctx.config.root, report_settings)
                except OSError as exc:
                    failed = True
                    _log(ctx, f"error: the review report could not be written: {exc}")
                else:
                    if not delivery.ok:
                        failed = True
                        _log(ctx, f"error: {delivery.note}")
            if watch is not None:  # shadow writes the alert file and runs no hook, like every other report
                failed = not _memory_alert(ctx, governor, result, watch, report_settings, hooks=mode != SHADOW) or failed
            count += 1
            if report_settings.every_minutes > 0:
                now = ctx.services.clock()
                if next_report is None or now >= next_report:
                    first = next_report is None
                    next_report = now + _minutes(report_settings.every_minutes)
                    try:
                        _deliver_report(ctx, governor=governor, quiet=True, first=first, hooks=mode != SHADOW)
                    except (OSError, sqlite3.Error) as exc:  # a full disk or a locked file must not stop the governor
                        failed = True
                        _log(ctx, f"error: the periodic report could not be written: {exc}")
            if args.once or (args.ticks is not None and count >= args.ticks):
                break
            sleep(args.interval)
    except KeyboardInterrupt:
        _log(ctx, f"gov {mode} stopped after {count} tick(s)")
        return EXIT_OK
    return EXIT_PROBLEMS if failed else EXIT_OK


def _memory_alert(ctx: Any, governor: Governor, result: TickResult, watch: danger.DangerWatch,
                  report_settings: report.ReportSettings, *, hooks: bool = True) -> bool:
    """After a tick: write a memory alert when a danger line is crossed (at most once per
    cool-down). It only reads the process table; nothing is stopped or signalled. ``hooks``
    False (shadow mode): the alert files are written and the ``[report] hook`` is not run.
    False when the alert could not be written or its hook failed."""
    snapshot = governor.last_snapshot
    if snapshot is None:
        return True
    commit = (ctx.services.commit_percent or danger.commit_percent)()
    memory = danger.memory_from(snapshot.hardware, commit)
    tasks = []
    for task in snapshot.tasks:
        if task.id not in snapshot.running:
            continue
        match = re.search(governor.settings.folder_pattern, task.original_command or task.command or "")
        folder = next((group for group in match.groups() if group), "") if match else ""
        tasks.append(danger.TaskRef(task.id, task.command or task.original_command, folder, task.label or ""))
    locks = [danger.LockRef(name, state.pid, state.owner) for name, state in snapshot.locks.items() if state.held]
    held = sum(any(agreement.reason_group([reason])[0] == agreement.HARDWARE for reason in decision.reasons)
               for decision in result.decisions)
    processes = ctx.services.processes or danger.read_processes
    alert = watch.check(memory, result.at, processes, tasks, locks, held)
    if alert is None:
        return True
    path = danger.alert_path(ctx.config.root / report_settings.dir, result.at)
    hook = (list(report_settings.hook) or None) if hooks else None
    try:
        delivery = report.deliver(report.Report(alert.markdown, alert.data), hook,
                                  path=path, timeout_s=report_settings.hook_timeout_s)
    except OSError as exc:
        _log(ctx, f"error: the memory alert could not be written: {exc}")
        return False
    _log(ctx, f"memory alert written to {delivery.path}: {'; '.join(alert.crossed)}")
    if delivery.note:
        _log(ctx, f"error: {delivery.note}")
    return delivery.ok


def _print_tick(ctx: Any, result: TickResult, shown: dict[int, tuple[Any, ...]]) -> None:
    counts: dict[str, int] = {}
    for decision in result.decisions:
        counts[decision.action] = counts.get(decision.action, 0) + 1
    summary = ", ".join(f"{counts[name]} {word}" for name, word in (("release", "released"), ("hold", "held"),
                                                                  ("skip", "skipped")) if counts.get(name))
    taken = f"; did: {', '.join(result.actions_taken)}" if result.actions_taken else ""
    verb = "would release" if result.mode == SHADOW else "released"
    if result.mode == SHADOW and counts.get(RELEASE):
        summary = summary.replace("released", verb)
    _log(ctx, f"{result.mode}: {summary or 'no candidates'}{taken}", result.at)
    for note in result.config_notes_new:  # about the config, not this tick: once per config load (D48)
        ctx.say(f"  config note: {note}")
    for event in result.idle:
        ctx.say(f"  idle: {event.message}")
    for item in result.owed:
        ctx.say(f"  unreviewed: {item.describe()}")
    for grower in result.disk_warnings:
        ctx.say(f"  disk: {grower.describe()}")
    for outcome in result.outcomes:
        ctx.say(f"  {outcome.decision} {outcome.task_id} ({outcome.lane or '-'}): {outcome.failure_class or '-'}"
                + (f" - {outcome.evidence}" if outcome.evidence and outcome.failure_class != "ok" else ""))
        for note in outcome.notes:
            ctx.say(f"      {note}")
    for decision in result.decisions:
        # an unchanged hold is printed once, notes included; live numbers in it are no change (issue 49)
        key = (decision.action, reason_key(decision.reasons), decision.via, reason_key(decision.notes))
        if shown.get(decision.task_id) == key and decision.action != RELEASE:
            continue
        shown[decision.task_id] = key
        where = f"{decision.lane or '-'}, {decision.status}"
        if decision.action == RELEASE:
            line = f"  release {decision.task_id} ({where}) via {decision.via}"
        else:
            line = f"  {decision.action} {decision.task_id} ({where}): " + "; ".join(decision.reasons)
            if decision.via:
                line += f" [{decision.via}]"
        ctx.say(line)
        for note in decision.notes:
            ctx.say(f"      note: {note}")
    for error in result.errors:
        ctx.say(f"  error: {error}")
    for note in result.notes:
        ctx.say(f"  note: {note}")


@_problems
def _gov_status(ctx: Any) -> int:
    if ctx.args.html:
        from trefoil.cli_status import write_status_page

        return write_status_page(ctx, _last_report(ctx))
    rows = read_decision_log(ctx.config.state_dir / LOG_FILE)
    latest: dict[str, dict[str, Any]] = {}
    caps: dict[str, dict[str, Any]] = {}  # lane -> its last [lanes.X.scale] change
    hazards: dict[tuple[str, str], dict[str, Any]] = {}  # (mode, group) -> its newest restart_hazard row
    last_tick = None
    for row in rows:
        if row.get("at"):
            last_tick = row
        if row.get("task") is not None:
            latest[str(row["task"])] = row
        elif row.get("event") == "scale" and isinstance(row.get("lane"), str):
            caps[row["lane"]] = row
        elif row.get("event") == groupwatch.EVENT and isinstance(row.get("group"), str):
            hazards[(str(row.get("mode", "")), row["group"])] = row
    standing = [row for _, row in sorted(hazards.items()) if not row.get("cleared")]
    ordered = sorted(latest.values(), key=lambda row: str(row.get("at", "")), reverse=True)[: max(ctx.args.limit, 0)]
    power = FullPower(ctx.config.state_dir, load_rules(ctx.config.root), ctx.services.clock).status()
    holds = ctx.queue.holds() if ctx.config.db_path.exists() else {}
    if ctx.args.json:
        ctx.say(json.dumps({"power": power.to_dict() if power else None,
                            "holds": {lane: to_iso(until) for lane, until in holds.items()},
                            "lane_caps": caps, "restart_hazards": standing, "last": last_tick, "tasks": ordered},
                           indent=2, ensure_ascii=False))
        return EXIT_OK
    ctx.say(power.describe() if power else "full power is off")
    for lane, until in sorted(holds.items()):
        ctx.say(f"lane {lane} holds new starts until {to_iso(until)}")
    for lane, row in sorted(caps.items()):
        ctx.say(f"lane {lane} cap {row.get('cap')} of max_parallel {row.get('max_parallel')} since "
                f"{str(row.get('at', ''))[:19]} ({row.get('mode', '?')}): {row.get('why', '')}")
    for row in standing:
        ctx.say(f"{row.get('message', '')} (since {str(row.get('at', ''))[:19]}, {row.get('mode', '?')}); "
                f"fix: {row.get('fix', '')}")
    if not rows:
        ctx.say("No governor decisions yet. Try: trefoil gov shadow --once")
        return EXIT_OK
    ctx.say(f"last record: {last_tick.get('at')} ({last_tick.get('mode', '?')} mode)")
    table = [("TASK", "DECISION", "LANE", "STATUS", "AT", "WHY")]
    for row in ordered:
        why = "; ".join(_texts(row.get("reasons"))) or "; ".join(_texts(row.get("notes"))) or str(row.get("evidence") or "")
        decision = str(row.get("decision") or row.get("event") or "")
        if row.get("event") == "outcome" and row.get("class"):
            decision = f"{decision}:{row['class']}"
        if decision == RELEASE and not row.get("taken"):
            decision = "release (shadow)" if row.get("mode") == SHADOW else "release (failed)"
        table.append((str(row["task"]), decision, str(row.get("lane") or "-"), str(row.get("status") or row.get("result") or ""),
                      str(row.get("at", ""))[:19], _clip(why, 100)))
    widths = [max(len(item[column]) for item in table) for column in range(5)]
    for item in table:
        ctx.say("  ".join(cell.ljust(width) for cell, width in zip(item[:5], widths, strict=True)) + "  " + item[5])
    return EXIT_OK


@_problems
def _gov_agreement(ctx: Any) -> int:
    args = ctx.args
    now = ctx.services.clock()
    since = None
    if args.since:
        try:
            since = _since(args.since, now)
        except ValueError as exc:
            ctx.complain(f"trefoil: --since: {exc}")
            return EXIT_USAGE
    if not _positive(args.window_min, MAX_WINDOW_MIN) or (args.tick_s is not None
                                                          and not _positive(args.tick_s, MAX_INTERVAL_S)):
        ctx.complain(f"trefoil: --window-min must be above 0 and at most {MAX_WINDOW_MIN:g} minutes, and --tick-s "
                     f"above 0 and at most {MAX_INTERVAL_S:g} seconds")
        return EXIT_USAGE
    settings = load_governor_settings(ctx.config)
    client = make_client(ctx.config, settings, run=ctx.services.pueue_run or subprocess.run)
    tasks = client.status()  # a PueueError is printed by @_problems
    rows = read_decision_log(ctx.config.state_dir / LOG_FILE)
    result = agreement.compare(rows, tasks, settings.groups, now, since=since, window_minutes=args.window_min,
                               tick_seconds=args.tick_s, threshold=settings.takeover_agreement_min,
                               groups_paused=settings.groups_paused,
                               accounts={name: lane.account for name, lane in ctx.config.lanes.items() if lane.account})
    if args.json:
        ctx.say(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
    else:
        ctx.say(agreement.render(result))
    return EXIT_OK if result.ready else EXIT_PROBLEMS


def _since(text: str, now: datetime) -> datetime:
    """An ISO time with an offset, or a span back from now: 90m, 24h, 7d."""
    value = text.strip().lower()
    units = {"m": 1, "h": 60, "d": 1440}
    if value[-1:] in units and value[:-1].replace(".", "", 1).isdigit():
        try:
            return now - timedelta(minutes=float(value[:-1]) * units[value[-1]])
        except OverflowError:
            raise ValueError(f"{text!r} reaches back before the year 1") from None
    return from_iso(text)


MAX_INTERVAL_S = 86400.0  # --interval and --tick-s: a day
MAX_WINDOW_MIN = 10080.0  # --window-min: a week


def _positive(value: float | None, upper: float) -> bool:
    """A number above 0 and at most ``upper``: not NaN, not infinite (argparse's float takes both)."""
    return value is not None and math.isfinite(value) and 0 < value <= upper


@_problems
def _gov_explain(ctx: Any) -> int:
    rows = read_decision_log(ctx.config.state_dir / LOG_FILE)
    mode = ctx.args.mode or next((row["mode"] for row in reversed(rows) if row.get("mode") in MODES), SHADOW)
    governor = _governor(ctx, record=False)
    governor.scale_mode = mode  # decided as shadow (nothing is released), with that mode's scaled lane caps
    result = governor.tick(SHADOW)
    task = next((item for item in governor.tasks if item.id == ctx.args.task), None)
    if task is None:
        for error in result.errors:
            ctx.complain(f"trefoil: {error}")
        if result.errors:
            return EXIT_PROBLEMS
        ctx.complain(f"trefoil: task {ctx.args.task} is not in the queue")
        return EXIT_USAGE
    task_profile = governor.last_profiles.get(task.id) or profile_task(
        task, ctx.config, governor.settings, effort_tier=governor.effort_tier)
    lane = governor.settings.groups.get(task.group)
    ctx.say(f"task {task.id}: {task.describe()}, group {task.group}" + (f", label {task.label}" if task.label else ""))
    if not lane:
        ctx.say(f"group {task.group} is not governed ([governor.groups] maps: "
                f"{', '.join(f'{name} -> {mapped}' for name, mapped in governor.settings.groups.items()) or 'nothing'})")
        return EXIT_OK
    ctx.say(f"lane {lane}, seat {task_profile.seat or '-'}, folder {task_profile.folder or '-'}")
    for paused in groupwatch.paused_groups(governor.tasks, governor.queue_groups, {task.group: lane},
                                           governor.settings.groups_paused):
        ctx.say(paused.describe())
    ctx.say(f"effort {task_profile.effort or '-'} ({task_profile.effort_source or 'none'}): {task_profile.effort_reason}")
    if governor.model_for is not None and task_profile.effort:
        ctx.say(f"model: {governor.model_for(lane, task_profile.effort)}")
    ctx.say(f"resources: {', '.join(task_profile.resources) or 'none'}; estimate {task_profile.estimate_minutes:g} min")
    _, added = counted_demands(ctx.config, task_profile.demands)
    if added:  # a GPU task without amounts is counted with the gpu-heavy estimate: say so, or a RAM hold looks odd
        ctx.say(f"counted at admission with {'; '.join(added)}")
    if task_profile.after:
        ctx.say(f"after: {', '.join(task_profile.after)} (released only once each of these succeeded)")
    for note in task_profile.notes:
        ctx.say(f"profile note: {note}")
    group_notes = [note for note in result.config_notes if note.startswith(f"group {task.group} ")]
    for note in dict.fromkeys([*task_profile.config_notes, *group_notes]):  # the task's, and its group's (D48)
        ctx.say(f"config note: {note}")
    if mode != SHADOW:
        ctx.say(f"decided as shadow would, with the scaled lane caps of {mode} mode")
    decision = result.decision(task.id)
    if decision is not None:
        ctx.say(f"decision now: {decision.action}" + (f" via {decision.via}" if decision.via else ""))
        for reason in decision.reasons:
            ctx.say(f"  - {reason}")
        for note in decision.notes:
            ctx.say(f"  note: {note}")
    elif task.status == DONE and governor.outcome_hook is not None:
        failure, _, notes = governor.outcome_hook.classify(task, task_profile)
        if failure is None:
            ctx.say("finished without running: a task it waits for did not succeed")
        else:
            ctx.say(f"finished: {failure.kind} ({failure.evidence}); handling {failure.handling.action}: {failure.handling.note}")
        for note in notes:
            ctx.say(f"  note: {note}")
    elif task.status == PAUSED:
        ctx.say(f"not a candidate: {governor.left_alone_reason(task)}")
    else:
        ctx.say(f"not a candidate: the queue has it {task.status}")
    if task.status == PAUSED:
        ctx.say("guards: not run for a paused task (it was admitted before it was paused)")
    elif governor.guard_eval is not None and governor.last_snapshot is not None:
        hits = list(governor.guard_eval(task, task_profile, governor.last_snapshot))
        ctx.say("guards: " + ("none fired" if not hits else ""))
        for hit in hits:
            ctx.say("  - " + (hit.describe() if hasattr(hit, "describe") else f"{hit[0]}: {hit[1]}"))
    for item in paused_runs(rows, [task], governor.settings, result.at):
        if item["task"] == task.id and item["start"] == (to_iso(task.start) if task.start else ""):
            ctx.say(f"pause: {item['line'].split(': ', 1)[-1]}")  # with the answer files written while paused (D76)
    logged = [row for row in rows if str(row.get("task")) == str(task.id) and row.get("event") not in PAUSE_EVENTS]
    if logged:
        row = logged[-1]
        what = row.get("decision") or row.get("event") or "a line"
        if row.get("event") == "outcome" and row.get("class"):
            what = f"{what}:{row['class']}"
        ctx.say(f"last logged: {what} at {row.get('at')} ({row.get('mode')} mode)")
    for error in result.errors:
        ctx.say(f"error: {error}")
    return EXIT_OK


# -- quick -------------------------------------------------------------------------------------


@_problems
def _quick(ctx: Any) -> int:
    text = _text_or_file(ctx.args.brief)
    rules = load_rules(ctx.config.root)
    power = FullPower(ctx.config.state_dir, rules, ctx.services.clock)
    chooser = effort_chooser(ctx.config, rules, planner.load_settings(ctx.config.root), power, lambda: {}, ctx.services.clock)
    built = quick.build_task_folder(text, ctx.args.area, ctx.args.lane, Path(ctx.args.folder), ctx.config,
                                    effort_fn=chooser, skills=ctx.args.skill, dry_run=ctx.args.dry_run,
                                    overwrite=ctx.args.overwrite, why=ctx.args.why, force=ctx.args.force)
    for issue in built.lint:
        ctx.complain(f"lint {issue}")
    if built.dry_run:
        for name, content in built.files.items():
            ctx.say(f"===== {name}")
            ctx.say(content.rstrip("\n"))
        ctx.say(f"(dry run: nothing written to {built.folder})")
        return EXIT_OK
    for path in built.written:
        ctx.say(f"wrote {path}")
    ctx.say(f"effort {built.card.effort}: " + "; ".join(
        line for line in built.files.get(quick.EFFORT_REASON_FILE, "").splitlines() if line))
    return EXIT_OK


# -- guards ------------------------------------------------------------------------------------


@_problems
def _guards_list(ctx: Any) -> int:
    guard_set = guards.load_guards(ctx.config.root, ctx.config)
    if ctx.args.json:
        ctx.say(json.dumps([{"name": g.name, "action": g.action, "source": g.source, "checks": g.checks,
                             "incident": g.incident, "reason": g.reason} for g in guard_set.guards], indent=2))
        return EXIT_OK
    for guard in guard_set.guards:
        ctx.say(f"{guard.name}  [{guard.action}]  ({guard.source})")
        if guard.checks:
            ctx.say(f"    checks: {guard.checks}")
    ctx.say(f"{len(guard_set.guards)} guard(s) in force")
    return EXIT_OK


@_problems
def _guards_test(ctx: Any) -> int:
    results = guards.test_examples(guards.load_guards(ctx.config.root, ctx.config).guards)
    ctx.say(guards.render_results(results))
    return EXIT_PROBLEMS if any(not result.ok for result in results) else EXIT_OK


@_problems
def _guards_proposals(ctx: Any) -> int:
    found = guards.list_proposals(ctx.config.state_dir)
    if not found:
        ctx.say("No guard proposals.")
        return EXIT_OK
    for path in found:
        ctx.say(f"{path.stem}  {path}")
    ctx.say("Edit one, run `trefoil guards test`, then `trefoil guards accept NAME`.")
    return EXIT_OK


@_problems
def _guards_accept(ctx: Any) -> int:
    target = guards.accept_proposal(ctx.config.root, ctx.args.name, ctx.config.state_dir)
    ctx.say(f"accepted {ctx.args.name} into {target}")
    return EXIT_OK


# -- lint --------------------------------------------------------------------------------------


def _write_list_beside(brief: Path, root: Path) -> tuple[list[str] | None, str]:
    """The write list in ``ALLOWED_WRITES.txt`` next to the brief (``None``: no such file) and
    the brief's folder relative to the project root (empty when it is outside the root)."""
    folder = brief.resolve().parent
    try:
        shown = folder.relative_to(root.resolve()).as_posix()
    except ValueError:
        shown = ""
    try:
        lines = (folder / ALLOWED_WRITES_FILE).read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return None, "" if shown == "." else shown
    allowed = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    return allowed, "" if shown == "." else shown


@_problems
def _lint(ctx: Any) -> int:
    path = Path(ctx.args.file)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        ctx.complain(f"trefoil: cannot read {path}: {exc}")
        return EXIT_USAGE
    folder = Path(ctx.args.folder) if ctx.args.folder else ctx.config.root
    allowed, task_folder = _write_list_beside(path, ctx.config.root)
    issues = brieflint.lint(text, brieflint.listing(folder), ctx.config, seat=ctx.args.seat,
                            task_type=ctx.args.task_type, root=ctx.config.root,
                            allowed_writes=allowed, task_folder=task_folder)
    issues = [*issues, *_owner_words_issues(text, ctx.config.state_dir), *_handoff_order_issues(text, ctx.config)]
    if ctx.args.json:
        ctx.say(json.dumps([issue.to_dict() for issue in issues], indent=2, ensure_ascii=False))
    else:
        ctx.say(brieflint.render_issues(issues))
    return EXIT_PROBLEMS if brieflint.has_errors(issues) else EXIT_OK


def _owner_words_issues(text: str, state_dir: Path) -> list[brieflint.LintIssue]:
    """OW01: the brief's verbatim owner request against the sealed words, as the governor
    checks it at every release (D49)."""
    front, _, _ = split_front_matter(text)
    seals, problems = ownerwords.load_seals(state_dir)
    found = ownerwords.check(text, front or {}, seals)
    issues = [brieflint.LintIssue("OW01", "error", f"{found.status}: {found.reason}")] if found.problem else []
    issues.extend(brieflint.LintIssue("OW01", "warn", f"seal store: {problem}") for problem in problems)
    return issues


def _handoff_order_issues(text: str, config: Any) -> list[brieflint.LintIssue]:
    """OW02: the owner's words first, then each ``[governor] analysis_from`` lane's section (D51)."""
    try:
        settings = load_governor_settings(config)
    except ConfigError:
        settings = None
    if settings is not None and settings.handoff_order == "off":
        return []
    front, _, _ = split_front_matter(text)
    seat = str((front or {}).get("seat") or "")
    analysts = settings.analysis_from if settings is not None and seat not in settings.analysis_exempt_seats else ()
    found = ownerwords.order(text, front or {}, analysts)
    return [brieflint.LintIssue("OW02", "error", f"{found.status}: {found.reason}")] if found.problem else []


@_problems
def _seal(ctx: Any) -> int:
    state_dir = ctx.config.state_dir
    if ctx.args.list:
        seals, problems = ownerwords.load_seals(state_dir)
        if not seals:
            ctx.say("No owner request is sealed yet.")
        for item in seals:
            note = f" ({item.note})" if item.note else ""
            ctx.say(f"{item.id}  {item.at}{note}\n  {ownerwords.normalize(item.text)}")
        for problem in problems:
            ctx.complain(f"trefoil: {problem}")
        return EXIT_PROBLEMS if problems else EXIT_OK
    if not ctx.args.request:
        ctx.complain("trefoil: give the owner's request (or a file that holds it), or --list")
        return EXIT_USAGE
    try:
        sealed, added = ownerwords.seal(state_dir, _text_or_file(ctx.args.request), at=utcnow(), note=ctx.args.note)
    except ValueError as exc:
        ctx.complain(f"trefoil: {exc}")
        return EXIT_USAGE
    ctx.say(f"{'sealed' if added else 'already sealed'} {sealed.id}")
    ctx.say(f"put it on the brief as: Owner's request, verbatim: {ownerwords.normalize(sealed.text)}")
    return EXIT_OK


# -- report ------------------------------------------------------------------------------------


@_problems
def _report(ctx: Any) -> int:
    since = None
    if ctx.args.since:
        try:
            since = from_iso(ctx.args.since)
        except ValueError as exc:
            ctx.complain(f"trefoil: --since: {exc}")
            return EXIT_USAGE
    elif not ctx.args.all:  # since the last report; the first one covers [report] first_window_hours
        since = report.report_since(ctx.services.clock(), _last_report(ctx), report.load_settings(ctx.config.root))
    built = _deliver_report(ctx, since=since, deliver=not ctx.args.no_deliver, as_json=ctx.args.json)
    return EXIT_OK if built else EXIT_PROBLEMS


def _acceptance_debt(ctx: Any, settings: Any, report_settings: report.ReportSettings, tasks: Sequence[Any],
                     rows: Sequence[Mapping[str, Any]], now: datetime):
    """What the owner report lists as unreviewed: finished tasks without a review marker or an
    accepting outcome row, and the open pull requests of ``[report] debt_repos``. ``None`` for
    the tasks when the debt list is off. Pull requests are read with ``gh``; a failure is a note."""
    wanted = report_settings.debt
    if not wanted.enabled:
        return None, (), ()
    root = ctx.config.root

    def shown(folder: Path) -> str:
        try:
            return folder.resolve().relative_to(root.resolve()).as_posix()
        except (ValueError, OSError):
            return folder.as_posix()

    owed = debt.unaccepted(tasks, settings.groups, now, wanted, accepted=debt.accepted_rows(rows),
                           folder_of=lambda task: find_folder(task, settings.folder_pattern), show=shown)
    if not wanted.repos:
        return owed, (), ()
    pulls, pull_notes = debt.open_pull_requests(wanted.repos, now, wanted.minutes, getattr(ctx.services, "gh_run", None))
    return owed, pulls, pull_notes


def _drives(config: Any, settings: GovernorSettings, tasks: Any) -> list[diskwatch.Drive]:
    """Free space for every drive the lanes' paths live on: the working directory and the task
    folder of each task of a governed group, and the path the disk floor is read at."""
    pairs: dict[tuple[str, str], None] = {(str(config.disk_path), ""): None}
    for task in tasks:
        lane = settings.groups.get(task.group)
        if not lane:
            continue
        if task.path:
            pairs[(task.path, lane)] = None
        folder = find_folder(task, settings.folder_pattern)
        if folder is not None:
            pairs[(str(folder), lane)] = None
    return diskwatch.drives(pairs)


def _deliver_report(ctx: Any, *, governor: Governor | None = None, since: datetime | None = None,
                    deliver: bool = True, as_json: bool = False, quiet: bool = False, first: bool = False,
                    hooks: bool = True) -> bool:
    """``first``: the first report of a ``gov`` loop, which covers at most the last
    ``[report] first_window_hours`` (never back to a report made long before the loop started)."""
    now = ctx.services.clock()
    settings = load_governor_settings(ctx.config)
    report_settings = report.load_settings(ctx.config.root)
    rules = load_rules(ctx.config.root)
    notes: list[str] = []
    states: Mapping[str, Any] | None = None  # the queue's groups; None: not read
    if governor is not None:
        tasks = list(governor.tasks)
        states = governor.queue_groups
        since = since or report.report_since(now, _last_report(ctx), report_settings, first=first)
    elif settings.groups:
        try:
            tasks, states = make_client(ctx.config, settings, ctx.services.pueue_run or subprocess.run).read()
        except Exception as exc:  # the decision log still says a lot
            tasks = []
            notes.append(f"the queue could not be read: {exc}")
    else:
        tasks = []
        notes.append("no governed groups in [governor.groups]; the report shows the decision log only")
    holds = dict(ctx.queue.holds()) if ctx.config.db_path.exists() else {}
    if governor is not None:
        for lane, (until, _) in governor.lane_holds.items():
            holds[lane] = max(until, holds.get(lane, until))
    rows = list(read_decision_log(ctx.config.state_dir / LOG_FILE))
    owed, pulls, pull_notes = _acceptance_debt(ctx, settings, report_settings, tasks, rows, now)
    built = compose_report(
        ctx.config, rows, tasks, now, since=since, settings=settings,
        report_settings=report_settings, rules=rules, planner_settings=planner.load_settings(ctx.config.root),
        power=FullPower(ctx.config.state_dir, rules, ctx.services.clock), lane_holds=holds, notes=notes,
        debt_items=owed, pull_requests=pulls, debt_notes=pull_notes,
        drives=_drives(ctx.config, settings, tasks), groups=states,
    )
    if not quiet:
        ctx.say(json.dumps(built.to_dict(), indent=2, ensure_ascii=False) if as_json else built.markdown.rstrip("\n"))
    if not deliver:
        return True
    path = report.report_path(ctx.config.root / report_settings.dir, now)
    hook = report_settings.hook if hooks else None
    delivery = report.deliver(built, hook, path=path, timeout_s=report_settings.hook_timeout_s)
    _save_last_report(ctx, now)
    if quiet:
        _log(ctx, f"report written to {delivery.path}")
    else:
        ctx.complain(f"report written to {delivery.path}")
    if delivery.note:
        ctx.complain(f"trefoil: {delivery.note}")
    return delivery.ok


def _last_report(ctx: Any) -> datetime | None:
    try:
        data = json.loads((ctx.config.state_dir / REPORT_STATE).read_text(encoding="utf-8"))
        return from_iso(data["last"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_last_report(ctx: Any, now: datetime) -> None:
    path = ctx.config.state_dir / REPORT_STATE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"last": to_iso(now)}) + "\n", encoding="utf-8")
    except OSError as exc:
        ctx.complain(f"trefoil: cannot record the report time: {exc}")


# -- power -------------------------------------------------------------------------------------


def _power(ctx: Any) -> FullPower:
    return FullPower(ctx.config.state_dir, load_rules(ctx.config.root), ctx.services.clock)


@_problems
def _power_full(ctx: Any) -> int:
    """Full power after the owner types a confirmation with a one-time code at an interactive
    terminal (D40). Without a terminal it is refused: the phrase is in the help, so a script
    or an agent's shell could repeat it, but it cannot know a code printed only on the owner's
    screen. The end time is capped by ``[power] max_hours``."""
    switch = _power(ctx)
    max_hours = load_max_hours(ctx.config.root)
    try:
        until = parse_until(ctx.args.until, ctx.services.clock())
    except PowerError as exc:
        ctx.complain(f"trefoil: {exc}")
        return EXIT_USAGE
    if not ctx.interactive():
        switch.refuse("not asked at an interactive terminal")
        ctx.complain("trefoil: full power is confirmed by the owner at an interactive terminal; it cannot be turned "
                     "on from a script or a redirected input (D40)")
        return EXIT_USAGE
    expected = f"{CONFIRM_PHRASE} {secrets.token_hex(3)}"
    typed = ctx.ask(f"Full power puts every lane at its top allowed tier until {to_iso(until)}.\n"
                    f"To confirm, type: {expected}\n> ")
    if " ".join((typed or "").split()) != expected:
        switch.refuse("the typed confirmation did not match")
        ctx.complain("trefoil: the confirmation did not match; full power stays off")
        return EXIT_USAGE
    try:
        state = switch.start(until, CONFIRM_PHRASE, max_hours=max_hours)
    except PowerError as exc:
        ctx.complain(f"trefoil: {exc}")
        return EXIT_USAGE
    ctx.say(state.describe())
    rules = switch.rules
    for name in sorted(rules.lanes):
        ctx.say(f"  lane {name}: " + switch.effective_effort(name, rules.default).reason)
    ctx.say("It ends by itself; `trefoil power off` ends it now. Owner caps and parallel limits stay as they are.")
    return EXIT_OK


@_problems
def _power_off(ctx: Any) -> int:
    ctx.say("full power is now off" if _power(ctx).stop() else "full power was already off")
    return EXIT_OK


@_problems
def _power_status(ctx: Any) -> int:
    switch = _power(ctx)
    switch.sweep()
    state = switch.status()
    if ctx.args.json:
        ctx.say(json.dumps({"on": state is not None, **(state.to_dict() if state else {})}, indent=2))
    else:
        ctx.say(state.describe() if state else "full power is off")
    return EXIT_OK


# -- route, method, skills ---------------------------------------------------------------------------


@_problems
def _route_explain(ctx: Any) -> int:
    policy = routing.load_policy(ctx.config)
    history = routing.load_history(ctx.config.state_dir)
    candidates = routing.candidates_for(ctx.args.category, policy, ctx.config)
    decision = routing.next_lane(ctx.args.category, history, candidates, policy, card=ctx.args.card, text=ctx.args.text)
    ctx.say(f"category {ctx.args.category}: candidates {', '.join(candidates) or 'none'}")
    for score in decision.scores:
        ctx.say(f"  {score.describe()}")
    for problem in history.problems:
        ctx.say(f"  skipped log line: {problem}")
    if decision.ok:
        ctx.say(f"next lane: {decision.lane}: {decision.reason}")
        return EXIT_OK
    ctx.say(("refused: " if decision.refused else "no lane: ") + decision.reason)
    return EXIT_PROBLEMS


@_problems
def _method_suggest(ctx: Any) -> int:
    need: dict[str, Any] = {}
    for item in ctx.args.need:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            ctx.complain(f"trefoil: --need {item!r} must be KEY=VALUE")
            return EXIT_USAGE
        need[key.strip()] = _value(value.strip())
    reading = ctx.services.backend(ctx.config).read()
    choices = methods.suggest(ctx.args.kind, need, reading, methods.load_methods(ctx.config.root))
    if ctx.args.json:
        ctx.say(json.dumps([choice.to_dict() for choice in choices], indent=2))
        return EXIT_OK
    ctx.say(f"hardware: {methods.Ceilings.of(reading).describe()}")
    for rank, choice in enumerate(choices, 1):
        verdict = f"score {choice.score:.2f}" if choice.feasible else "ruled out"
        ctx.say(f"{rank}. {choice.method} ({verdict})")
        for reason in choice.reasons:
            ctx.say(f"     - {reason}")
    if not choices:
        ctx.say(f"no {ctx.args.kind} method is enabled in [methods]")
    return EXIT_OK


@_problems
def _skills_suggest(ctx: Any) -> int:
    if ctx.args.top < 1:
        ctx.complain("trefoil: --top must be 1 or more")
        return EXIT_USAGE
    roots = skills.roots_from_config(ctx.config.root)
    matches = skills.suggest(_text_or_file(ctx.args.brief), roots, top=ctx.args.top)
    if not matches:
        ctx.say("No skill matches this brief.")
        return EXIT_OK
    for match in matches:
        ctx.say(f"{match.name}  (score {match.score:g}; matched {', '.join(match.matched)})  {match.path}")
        if match.description:
            ctx.say(f"    {match.description}")
    return EXIT_OK


# -- helpers -------------------------------------------------------------------------------------


def _log(ctx: Any, message: str, at: datetime | None = None) -> None:
    ctx.say(f"[{to_iso(at or ctx.services.clock())}] {message}")


def _text_or_file(value: str) -> str:
    """The text itself, or the content of the file it names."""
    path = Path(value)
    try:
        if len(value) < 260 and "\n" not in value and path.is_file():
            return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        pass
    return value


def _value(text: str) -> Any:
    lowered = text.lower()
    if lowered in ("true", "yes"):
        return True
    if lowered in ("false", "no"):
        return False
    for kind in (int, float):
        try:
            return kind(text)
        except ValueError:
            continue
    return text


def _minutes(value: float) -> timedelta:
    return timedelta(minutes=value)


def _texts(value: object) -> list[str]:
    """A log row's reasons or notes as text: a hand-edited or merged log may hold a string,
    numbers or nothing there."""
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if item is not None and str(item)]
    return []


def _clip(text: str, width: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= width else text[: width - 3] + "..."
