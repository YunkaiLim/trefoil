"""Commands for the v1.2 owner requirements (CREW.md): ``version`` and ``reclaim`` (release
storage). Kept out of ``cli.py`` and ``cli_gov.py`` to keep them readable. None of these
commands talks to the external queue or touches a process."""

from __future__ import annotations

import functools
import json
import secrets
from collections.abc import Callable
from typing import Any

from trefoil import reclaim
from trefoil.exitcodes import EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE

_ERRORS = (reclaim.ReclaimError,)


def _problems(handler: Callable[[Any], int]) -> Callable[[Any], int]:
    """Print a module's own error (each problem on a line) instead of a traceback."""

    @functools.wraps(handler)
    def wrapped(ctx: Any) -> int:
        try:
            return handler(ctx)
        except _ERRORS as exc:
            problems = getattr(exc, "problems", None) or [str(exc)]
            for problem in problems:
                ctx.complain(f"trefoil: {problem}")
            return EXIT_USAGE

    return wrapped


def register(commands: Any) -> None:
    version = commands.add_parser("version", help="versions of a piece of work and the owner's verdict on each")
    actions = version.add_subparsers(dest="version_command", required=True, metavar="ACTION")
    add = actions.add_parser("add", help="record the next version of a work and the paths it produced")
    add.add_argument("work", metavar="WORK", help="what was tried again: a card id, a task folder, an asset name")
    add.add_argument("paths", metavar="PATH", nargs="+", help="a file or folder this version produced")
    add.add_argument("--lane", default="", help="the lane that made it")
    add.add_argument("--model", default="", help="the model that made it")
    add.add_argument("--task", default="", help="the task or job id")
    add.add_argument("--note", default="", help="a short note kept with the version")
    add.set_defaults(handler=_version_add)
    listing = actions.add_parser("list", help="the recorded versions, their verdicts and what can be reclaimed")
    listing.add_argument("work", metavar="WORK", nargs="?")
    listing.add_argument("--json", action="store_true", help="machine-readable output")
    listing.set_defaults(handler=_version_list)
    for verdict, text in (("accept", "the owner is satisfied with this version"),
                          ("reject", "the owner rejects this version")):
        judge = actions.add_parser(verdict, help=text)
        judge.add_argument("work", metavar="WORK")
        judge.add_argument("number", metavar="N", nargs="?", type=int, help="the version (default: the latest)")
        judge.add_argument("--why", default="", help="the reason, kept with the verdict")
        judge.set_defaults(handler=_version_verdict, verdict=verdict + "ed")

    reclaim_cmd = commands.add_parser(
        "reclaim", help="free the disk space of rejected versions whose work has an accepted version; lists only, "
                        "unless --apply or --trash")
    reclaim_cmd.add_argument("--work", metavar="WORK", help="one work only (default: every work)")
    how = reclaim_cmd.add_mutually_exclusive_group()
    how.add_argument("--apply", action="store_true", help="delete the listed paths for good, after the confirmation")
    how.add_argument("--trash", action="store_true", help="move them to [reclaim] trash_dir instead of deleting")
    how.add_argument("--purge", action="store_true", help="delete trash batches older than [reclaim] trash_days")
    reclaim_cmd.add_argument("--json", action="store_true", help="print the plan as data; removes nothing")
    reclaim_cmd.set_defaults(handler=_reclaim)


# -- version ---------------------------------------------------------------------------------------


@_problems
def _version_add(ctx: Any) -> int:
    args = ctx.args
    version = reclaim.add_version(ctx.config.state_dir, ctx.config.root, args.work, args.paths, at=ctx.services.clock(),
                                  lane=args.lane, model=args.model, task=args.task, note=args.note)
    ctx.say(f"recorded {version.name}: {', '.join(version.paths)}")
    return EXIT_OK


@_problems
def _version_list(ctx: Any) -> int:
    book = reclaim.load(ctx.config.state_dir)
    versions = book.versions(ctx.args.work)
    if ctx.args.work and not versions:
        raise reclaim.ReclaimError(f"no version of {ctx.args.work!r} is recorded")
    waiting = {(item.work, item.number) for item in book.reclaimable()}
    if ctx.args.json:
        ctx.say(json.dumps({"versions": [{**item.to_dict(), "reclaimable": (item.work, item.number) in waiting}
                                         for item in versions], "unreadable": book.unreadable}, indent=2))
        return EXIT_OK
    if not versions:
        ctx.say("No version is recorded yet (trefoil version add WORK PATH...).")
    for item in versions:
        made = " by " + "/".join(part for part in (item.lane, item.model) if part) if item.lane or item.model else ""
        state = item.verdict or "no verdict"
        if (item.work, item.number) in waiting:
            state += ", reclaimable" if not item.reclaimed_at else f", reclaimed {item.reclaimed_at}"
        why = f" ({item.why})" if item.why else ""
        ctx.say(f"{item.name}{made}: {state}{why}")
        for path in item.paths:
            ctx.say(f"    {path}")
    if book.unreadable:
        ctx.complain(f"trefoil: {book.unreadable} line(s) of {reclaim.VERSIONS_FILE} could not be read and were skipped")
    return EXIT_OK


@_problems
def _version_verdict(ctx: Any) -> int:
    args, now = ctx.args, ctx.services.clock()
    version = reclaim.set_verdict(ctx.config.state_dir, args.work, args.number, args.verdict, at=now, why=args.why)
    ctx.say(f"{version.name}: {version.verdict}")
    settings = reclaim.load_settings(ctx.config)
    if settings.on_accept == "off":
        return EXIT_OK
    found = reclaim.plan(reclaim.load(ctx.config.state_dir), settings, ctx.config, work=version.work)
    if not found.items:
        return EXIT_OK
    _print_plan(ctx, found)
    if settings.on_accept == "plan" or not found.removable:
        if found.removable:
            ctx.say("Nothing was removed ([reclaim] on_accept = \"plan\"). To free the space: "
                    f"trefoil reclaim --work {json.dumps(version.work)} --apply")
        return EXIT_OK
    return _remove(ctx, settings, found, settings.on_accept)


# -- reclaim ---------------------------------------------------------------------------------------


@_problems
def _reclaim(ctx: Any) -> int:
    args, now = ctx.args, ctx.services.clock()
    settings = reclaim.load_settings(ctx.config)
    if args.purge:
        if not _confirmed(ctx, settings, f"Delete every trash batch older than {settings.trash_days} day(s) under "
                                         f"{settings.trash_dir} for good."):
            return EXIT_USAGE
        freed, batches = reclaim.purge_trash(settings, now)
        ctx.say(f"purged {batches} trash batch(es), {reclaim.describe_size(freed)} freed")
        return EXIT_OK
    found = reclaim.plan(reclaim.load(ctx.config.state_dir), settings, ctx.config, work=args.work)
    if args.json:
        ctx.say(json.dumps(found.to_dict(), indent=2))
        return EXIT_OK
    if not found.items:
        ctx.say("Nothing to reclaim: no rejected version belongs to a work that has an accepted version.")
        return EXIT_OK
    _print_plan(ctx, found)
    if not (args.apply or args.trash):
        if found.removable:
            ctx.say("Nothing was removed. `trefoil reclaim --apply` deletes these paths; `--trash` moves them to the trash.")
        return EXIT_OK
    if not found.removable:
        return EXIT_OK
    return _remove(ctx, settings, found, reclaim.TRASH if args.trash else reclaim.DELETE)


def _print_plan(ctx: Any, found: reclaim.Plan) -> None:
    if found.removable:
        ctx.say(f"Reclaimable: {reclaim.describe_size(found.size)} in {len(found.removable)} path(s)")
    for item in found.removable:
        ctx.say(f"  {item.work} v{item.number}  {reclaim.describe_size(item.size):>10}  {item.files} file(s)  {item.path}")
    for item in found.skipped:
        ctx.say(f"  kept: {item.work} v{item.number}  {item.path}  ({item.reason})")


def _confirmed(ctx: Any, settings: reclaim.ReclaimSettings, what: str) -> bool:
    """The owner's confirmation before anything is removed. With ``[reclaim] confirm =
    "terminal"`` (the default) it is a one-time code typed at an interactive terminal: a
    script or an agent's shell cannot know a code printed only on the owner's screen (as for
    full power, D40). ``"none"`` is the owner's opt-in to removal without it."""
    if settings.confirm == "none":
        return True
    if not ctx.interactive():
        ctx.complain("trefoil: files are removed only after the owner confirms at an interactive terminal; nothing "
                     "was removed ([reclaim] confirm = \"terminal\")")
        return False
    expected = f"remove {secrets.token_hex(3)}"
    typed = ctx.ask(f"{what}\nTo confirm, type: {expected}\n> ")
    if " ".join((typed or "").split()) != expected:
        ctx.complain("trefoil: the confirmation did not match; nothing was removed")
        return False
    return True


def _remove(ctx: Any, settings: reclaim.ReclaimSettings, found: reclaim.Plan, action: str) -> int:
    verb = "Move to the trash" if action == reclaim.TRASH else "Delete for good"
    if not _confirmed(ctx, settings, f"{verb}: {len(found.removable)} path(s), {reclaim.describe_size(found.size)}."):
        return EXIT_USAGE
    result = reclaim.apply(found, settings, ctx.config, at=ctx.services.clock(), action=action)
    if action == reclaim.TRASH:
        ctx.say(f"moved {reclaim.describe_size(result.trashed)} to {settings.trash_dir}; it still takes space until "
                f"`trefoil reclaim --purge` (after {settings.trash_days} day(s))")
    else:
        ctx.say(f"freed {reclaim.describe_size(result.freed)}")
    for entry in result.failures:
        ctx.complain(f"trefoil: not removed: {entry.item.path} ({entry.detail})")
    return EXIT_PROBLEMS if result.failures else EXIT_OK
