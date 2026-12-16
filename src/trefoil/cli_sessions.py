"""``trefoil sessions``: compact the vendor CLIs' session histories once a day (SESSIONS.md).

``plan`` lists, ``compact`` copies (and with ``mode = "move"`` frees the originals),
``restore`` puts moved originals back, ``list`` shows the archive, ``schedule`` prints the
line that runs ``compact --if-due`` every day. None of these commands talks to the queue,
touches a process or sends anything anywhere."""

from __future__ import annotations

import functools
import json
from collections import Counter
from collections.abc import Callable
from typing import Any

from trefoil import sessions
from trefoil.config import ConfigError
from trefoil.exitcodes import EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE
from trefoil.timeutil import to_iso


def _problems(handler: Callable[[Any], int]) -> Callable[[Any], int]:
    @functools.wraps(handler)
    def wrapped(ctx: Any) -> int:
        try:
            return handler(ctx)
        except (sessions.SessionsError, ConfigError) as exc:
            for problem in getattr(exc, "problems", None) or [str(exc)]:
                ctx.complain(f"trefoil: {problem}")
            return EXIT_USAGE

    return wrapped


def register(commands: Any) -> None:
    cmd = commands.add_parser(
        "sessions", help="compress Claude Code, Codex and Antigravity session histories; daily with `schedule`"
    )
    actions = cmd.add_subparsers(dest="sessions_command", required=True, metavar="ACTION")

    def vendor_option(parser: Any) -> None:
        parser.add_argument("--vendor", action="append", choices=sessions.VENDORS, default=[],
                            help="only this tool (repeat for more; default: every enabled one)")

    show = actions.add_parser("plan", help="what a run would copy, free or leave alone; changes nothing")
    vendor_option(show)
    show.add_argument("--json", action="store_true", help="machine-readable output")
    show.set_defaults(handler=_plan)

    run = actions.add_parser("compact", help="copy quiet sessions into the archive, verified; with mode = \"move\" "
                                             "also remove the originals")
    vendor_option(run)
    run.add_argument("--if-due", action="store_true", help="do nothing when a run finished in the last 20 hours "
                                                           "(for a daily scheduler)")
    run.add_argument("--json", action="store_true", help="machine-readable summary")
    run.set_defaults(handler=_compact)

    back = actions.add_parser("restore", help="put moved originals back where they were, byte for byte")
    back.add_argument("paths", nargs="*", metavar="PATH", help="an original's path, as `sessions list` shows it")
    vendor_option(back)
    back.add_argument("--all", action="store_true", help="every moved original (of --vendor, if given)")
    back.add_argument("--keep-time", action="store_true",
                      help="give the file its old modification time (Claude Code may then delete it at start-up "
                           "when it is older than its cleanupPeriodDays)")
    back.set_defaults(handler=_restore)

    listing = actions.add_parser("list", help="what the archive holds and whether each original is still in place")
    vendor_option(listing)
    listing.add_argument("--moved", action="store_true", help="only originals that were removed")
    listing.add_argument("--json", action="store_true", help="machine-readable output")
    listing.set_defaults(handler=_list)

    when = actions.add_parser("schedule", help="print the line that runs `compact --if-due` every day; installs nothing")
    when.add_argument("--for", dest="system", choices=("linux", "systemd", "mac", "windows"), default="",
                      help="cron (linux, the default there), a systemd user timer, launchd (mac) or Task Scheduler")
    when.set_defaults(handler=_schedule)


@_problems
def _plan(ctx: Any) -> int:
    settings = sessions.load_settings(ctx.config)
    found = sessions.plan(settings, ctx.services.clock(), ctx.args.vendor)
    if ctx.args.json:
        ctx.say(json.dumps(found.to_dict(), indent=2))
        return EXIT_OK
    _describe_plan(ctx, settings, found)
    ctx.say("Nothing was changed. `trefoil sessions compact` does this.")
    return EXIT_OK


def _describe_plan(ctx: Any, settings: sessions.SessionSettings, found: sessions.Plan) -> None:
    size = sessions.describe_size
    ctx.say(f"mode = {settings.mode}, archive {settings.archive_dir}, sessions quiet for {settings.keep_days} day(s)")
    for vendor in settings.vendors:
        if not vendor.enabled or (ctx.args.vendor and vendor.name not in ctx.args.vendor):
            continue
        items = [item for item in found.items if item.vendor == vendor.name]
        counts = Counter(item.state for item in items)
        copy = [item for item in items if item.state in {"new", "changed"}]
        move = [item for item in items if item.wanted] if sessions.may_move(settings, vendor.name) else []
        line = (f"  {vendor.name}: {len(items)} file(s), {size(sum(item.size for item in items))}; "
                f"to copy {len(copy)} ({size(sum(item.size for item in copy))})")
        if move:
            line += f", originals to remove after the copy is verified {len(move)} ({size(sum(item.size for item in move))})"
        elif settings.mode == "move" and not vendor.allow_move:
            line += "; originals stay (allow_move = false)"
        rest = ", ".join(f"{counts[state]} {state}" for state in ("archived", "restored", "young", "active", "clash")
                         if counts[state])
        ctx.say(line + (f"; {rest}" if rest else ""))
        for item in items:
            if item.state == "clash":
                ctx.say(f"    left alone: {item.path} (a new file where a moved one was; restore or rename it)")
    for missing in found.missing:
        ctx.say(f"  not found: {missing}")


@_problems
def _compact(ctx: Any) -> int:
    settings = sessions.load_settings(ctx.config)
    now = ctx.services.clock()
    if ctx.args.if_due and not sessions.is_due(settings, now):
        before = sessions.last_run(settings)
        ctx.say(f"Not due: the last run finished at {to_iso(before) if before else '?'}.")
        return EXIT_OK
    found = sessions.plan(settings, now, ctx.args.vendor)
    if settings.mode == "plan":
        _describe_plan(ctx, settings, found)
        ctx.say("[sessions] mode = \"plan\": nothing was changed.")
        return EXIT_OK
    outcome = sessions.compact(settings, found, now)
    size = sessions.describe_size
    if ctx.args.json:
        ctx.say(json.dumps({
            "mode": settings.mode, "copied": len(outcome.copied), "moved": len(outcome.moved),
            "original_bytes": outcome.original_bytes, "packed_bytes": outcome.packed_bytes, "freed_bytes": outcome.freed,
            "digests": outcome.digests,
            "skipped": [{"path": str(item.path), "why": why} for item, why in outcome.skipped],
        }, indent=2))
    else:
        ctx.say(f"copied {len(outcome.copied)} session file(s): {size(outcome.original_bytes)} -> "
                f"{size(outcome.packed_bytes)} in {settings.archive_dir}")
        if settings.mode == "move":
            ctx.say(f"removed {len(outcome.moved)} original(s) after checking each copy, {size(outcome.freed)} freed; "
                    "`trefoil sessions restore` puts them back")
        else:
            ctx.say("originals untouched (mode = \"copy\")")
        for item, why in outcome.skipped:
            ctx.complain(f"trefoil: skipped {item.path}: {why}")
    return EXIT_PROBLEMS if outcome.skipped else EXIT_OK


@_problems
def _restore(ctx: Any) -> int:
    args = ctx.args
    if not args.paths and not args.all:
        ctx.complain("trefoil: name the originals to restore (paths from `trefoil sessions list --moved`), or --all")
        return EXIT_USAGE
    settings = sessions.load_settings(ctx.config)
    result = sessions.restore(settings, ctx.services.clock(), sources=args.paths, vendors=args.vendor,
                              keep_time=args.keep_time)
    for entry in result.restored:
        ctx.say(f"restored {entry.source}")
    for entry, why in result.skipped:
        ctx.complain(f"trefoil: not restored: {entry.source}: {why}")
    if not result.restored and not result.skipped:
        ctx.say("Nothing to restore: no original matching that was removed.")
    return EXIT_PROBLEMS if result.skipped else EXIT_OK


@_problems
def _list(ctx: Any) -> int:
    settings = sessions.load_settings(ctx.config)
    entries = [entry for entry in sessions.load_index(settings).values()
               if (not ctx.args.vendor or entry.vendor in ctx.args.vendor) and (not ctx.args.moved or entry.original_removed)]
    entries.sort(key=lambda entry: (entry.vendor, entry.source))
    if ctx.args.json:
        ctx.say(json.dumps([entry.__dict__ for entry in entries], indent=2))
        return EXIT_OK
    if not entries:
        ctx.say(f"The archive {settings.archive_dir} holds nothing yet.")
        return EXIT_OK
    size = sessions.describe_size
    for entry in entries:
        where = "original removed" if entry.original_removed else "original in place"
        ctx.say(f"{entry.vendor:<12} {size(entry.size):>10} -> {size(entry.packed):>10}  {where:<17}  {entry.source}")
    total = sum(entry.size for entry in entries)
    packed = sum(entry.packed for entry in entries)
    ctx.say(f"{len(entries)} file(s): {size(total)} as copied, {size(packed)} in the archive")
    return EXIT_OK


@_problems
def _schedule(ctx: Any) -> int:
    settings = sessions.load_settings(ctx.config)
    ctx.say(sessions.schedule_text(settings, ctx.config.root, ctx.args.system))
    return EXIT_OK
