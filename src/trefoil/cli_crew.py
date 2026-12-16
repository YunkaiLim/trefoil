"""Commands for the v1.2 owner requirements (CREW.md): ``version`` and ``reclaim`` (release
storage), ``channel`` (the crew channel and its phone page). Kept out of ``cli.py`` and
``cli_gov.py`` to keep them readable. ``score`` (evidence, scores and points), ``feedback``
(reports between lanes and their verdicts) and ``entropy`` (how much of the owner's request
a brief still carries, and how the work looks against the references he sealed) are here
too. None of these commands talks to the external queue or touches a process it did not
start (``entropy judge`` and ``entropy look-judge`` start the owner's configured commands)."""

from __future__ import annotations

import functools
import html
import json
import math
import os
import secrets
import sys
import time
from pathlib import Path
from collections.abc import Callable
from typing import Any

from trefoil import channel, crewhooks, entropy, feedback, lookcheck, ownerwords, reclaim, scoring
from trefoil.exitcodes import EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE

_ERRORS = (reclaim.ReclaimError, channel.ChannelError, scoring.ScoreError, feedback.FeedbackError, entropy.EntropyError)
TOKEN_ENV = "TREFOIL_CHANNEL_TOKEN"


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
    _register_channel(commands)


def _register_channel(commands: Any) -> None:
    chan = commands.add_parser("channel", help="the crew channel: what each lane is busy with, asks, flags, the phone page")
    actions = chan.add_subparsers(dest="channel_command", required=True, metavar="ACTION")
    post = actions.add_parser("post", help="say what a lane is doing, or ask, answer or flag another lane")
    post.add_argument("text", metavar="TEXT", nargs="*", help="what to say")
    post.add_argument("--lane", required=True, help="the lane that speaks (`owner` for the owner)")
    post.add_argument("--state", choices=channel.STATES, help="makes the post a status")
    post.add_argument("--kind", choices=channel.KINDS, help="default: status with --state, else note")
    post.add_argument("--task", default="", help="the task it is about (the queue's task id where there is one)")
    post.add_argument("--progress", type=int, metavar="PERCENT", help="how far the task is, 0 to 100")
    post.add_argument("--to", default="", help="the lane an ask, answer or flag is for")
    post.add_argument("--re", default="", metavar="ID", help="the post this answers or flags")
    post.set_defaults(handler=_channel_post)
    read = actions.add_parser("read", help="recent posts, oldest first")
    read.add_argument("--lane", help="posts from or to this lane")
    read.add_argument("--kind", choices=channel.KINDS)
    read.add_argument("--limit", type=int, default=30, metavar="N", help="how many (default 30)")
    read.add_argument("--json", action="store_true")
    read.set_defaults(handler=_channel_read)
    show = actions.add_parser("board", help="each lane's own word next to the governor's record, and where they differ")
    show.add_argument("--json", action="store_true")
    show.set_defaults(handler=_channel_board)
    page = actions.add_parser("html", help="write the channel as one self-contained page for a phone")
    page.add_argument("file", metavar="FILE", help="where to write it (- for stdout)")
    page.add_argument("--watch", type=float, metavar="S", help="rewrite it every S seconds until stopped")
    page.add_argument("--times", type=int, metavar="N", help="with --watch: stop after N writes")
    page.set_defaults(handler=_channel_html)
    serve = actions.add_parser("serve", help="serve the page read-only (this machine only, unless --host says otherwise)")
    serve.add_argument("--host", default="127.0.0.1", help="the address to listen on (default 127.0.0.1)")
    serve.add_argument("--port", type=int, help="default: [channel] port")
    serve.add_argument("--requests", type=int, metavar="N", help="stop after N requests")
    serve.set_defaults(handler=_channel_serve)
    _register_score(commands)
    _register_feedback(commands)


def _register_score(commands: Any) -> None:
    score = commands.add_parser("score", help="scores and points per lane and model, from recorded evidence")
    actions = score.add_subparsers(dest="score_command", required=True, metavar="ACTION")
    show = actions.add_parser("board", help="every lane and model: overall score, points, each dimension")
    show.add_argument("--json", action="store_true")
    show.set_defaults(handler=_score_board)
    why = actions.add_parser("why", help="the evidence behind a subject's score, newest first, each with its reason")
    why.add_argument("subject", metavar="SUBJECT", help="a lane, or lane/model as the board shows it")
    why.add_argument("--dimension", help="one dimension only")
    why.add_argument("--limit", type=int, default=20, metavar="N")
    why.set_defaults(handler=_score_why)
    rate = actions.add_parser("rate", help="the owner rates a lane's work on one dimension, 0 to 10")
    rate.add_argument("dimension", metavar="DIMENSION", help="for example creativity, companionship, commanding")
    rate.add_argument("rating", metavar="RATING", type=float, help="0 (worst) to 10 (best)")
    rate.add_argument("--lane", required=True)
    rate.add_argument("--model", default="")
    rate.add_argument("--task", default="")
    rate.add_argument("--why", required=True, help="the reason, kept with the rating")
    rate.set_defaults(handler=_score_rate)
    usage = actions.add_parser("usage", help="record the tokens a task used, as the lane's own CLI reported them")
    usage.add_argument("--lane", required=True)
    usage.add_argument("--tokens", required=True, type=int)
    usage.add_argument("--model", default="")
    usage.add_argument("--task", default="")
    usage.add_argument("--category", default="")
    kept = usage.add_mutually_exclusive_group()
    kept.add_argument("--kept", dest="good", action="store_const", const=True, help="the work was kept")
    kept.add_argument("--not-kept", dest="good", action="store_const", const=False, help="the work was thrown away")
    usage.set_defaults(handler=_score_usage, good=None)


def _register_feedback(commands: Any) -> None:
    fb = commands.add_parser("feedback", help="reports between lanes about serious mistakes, their verdicts and the counts")
    actions = fb.add_subparsers(dest="feedback_command", required=True, metavar="ACTION")
    report = actions.add_parser("report", help="one lane reports a mistake in another lane's work")
    report.add_argument("claim", metavar="CLAIM", nargs="+", help="what went wrong")
    report.add_argument("--from", dest="reporter", required=True, metavar="LANE", help="the lane that reports")
    report.add_argument("--about", dest="subject", required=True, metavar="LANE", help="the lane whose work it is")
    report.add_argument("--kind", required=True, choices=feedback.KINDS)
    report.add_argument("--severity", default="major", choices=feedback.SEVERITIES)
    report.add_argument("--task", default="", help="the task it is about (the queue's id where there is one)")
    report.add_argument("--model", default="", help="the subject's model, when known")
    report.add_argument("--evidence", default="", help="where to look: a file, a test, a log line")
    report.add_argument("--fix", default="", help="what should be done instead")
    report.set_defaults(handler=_feedback_report)
    listing = actions.add_parser("list", help="the reports and where each stands")
    listing.add_argument("--open", action="store_true", help="only those not settled")
    listing.add_argument("--json", action="store_true")
    listing.set_defaults(handler=_feedback_list)
    judge = actions.add_parser("judge", help="give a verdict on a report (a third lane, or the owner)")
    judge.add_argument("id", metavar="ID")
    judge.add_argument("verdict", choices=feedback.VERDICTS)
    judge.add_argument("--by", required=True, metavar="LANE", help="who judges: a lane, or `owner`")
    judge.add_argument("--why", default="")
    judge.set_defaults(handler=_feedback_judge)
    inbox = actions.add_parser("inbox", help="only the reports the owner has to look at, each with the reason")
    inbox.set_defaults(handler=_feedback_inbox)
    numbers = actions.add_parser("stats", help="right and wrong reports per reporter, confirmed mistakes per lane")
    numbers.add_argument("--json", action="store_true")
    numbers.set_defaults(handler=_feedback_stats)
    lessons = actions.add_parser("digest", help="a lane's confirmed mistakes with their corrections, for its next brief")
    lessons.add_argument("lane", metavar="LANE")
    lessons.add_argument("--limit", type=int, default=10, metavar="N")
    lessons.set_defaults(handler=_feedback_digest)
    _register_entropy(commands)


def _register_entropy(commands: Any) -> None:
    ent = commands.add_parser("entropy", help="how much of the owner's request a brief still carries, and who says so")
    actions = ent.add_subparsers(dest="entropy_command", required=True, metavar="ACTION")
    crit = actions.add_parser("criteria", help="the numbered criteria the owner's sealed words are read as")
    crit.add_argument("--seal", default="", metavar="ID", help="a seal's fingerprint (default: the latest seal)")
    crit.add_argument("--set", dest="set_file", metavar="FILE",
                      help="the owner's own list: one criterion per line, a hard one starts with !")
    crit.add_argument("--json", action="store_true")
    crit.set_defaults(handler=_entropy_criteria)
    for name, text, handler in (
            ("check", "measure a task folder's brief; exit code 1 when it would be held", _entropy_check),
            ("request", f"write {entropy.REQUEST_FILE}: what another lane is asked to mark", _entropy_request),
            ("judge", f"run the configured judge and keep its marks as {entropy.CHECK_FILE}", _entropy_judge),
            ("confirm", "the owner compared goal and brief: they agree, release it", _entropy_verdict),
            ("drifted", "the owner compared goal and brief: it drifted, keep it held until it is repaired", _entropy_verdict)):
        action = actions.add_parser(name, help=text)
        action.add_argument("folder", metavar="FOLDER", help="the task folder, or its brief file")
        action.add_argument("--lane", default="", help="the lane that does the task; its own marks are not counted")
        if name == "check":
            action.add_argument("--json", action="store_true")
        if name in ("request", "judge"):
            action.add_argument("--result", metavar="FILE", help="compare this result with the request, not the brief")
        if name in ("confirm", "drifted"):
            action.add_argument("--note", default="", help="a short note kept with the verdict")
        action.set_defaults(handler=handler, consistent=name == "confirm")
    fit = actions.add_parser("calibrate", help="the hold threshold and the production labels it rests on")
    fit.add_argument("--json", action="store_true")
    fit.set_defaults(handler=_entropy_calibrate)
    refs = actions.add_parser("refs", help="the pictures or clips the owner sealed as what the result should look like")
    refs.add_argument("--add", metavar="FILE", nargs="+", default=[], help="seal these next to his words (the owner, at a terminal)")
    refs.add_argument("--replace", action="store_true", help="with --add: instead of the references sealed so far")
    refs.add_argument("--clear", action="store_true", help="seal no references for these words any more")
    refs.add_argument("--note", default="", help="with --add: what these show, kept with them")
    refs.set_defaults(handler=_look_refs)
    for name, text, handler in (
            ("look", "where the look of the work stands against the references; exit code 1 when releases are held", _look_show),
            ("look-request", f"write {lookcheck.REQUEST_FILE}: what another lane is asked to look at", _look_request),
            ("look-judge", "capture, run the configured lane on references and shots, and record its look", _look_judge),
            ("look-answer", "record another lane's written answer to the request", _look_answer),
            ("look-ok", "the owner looked himself: the present look is what he wants, release", _look_verdict),
            ("look-off", "the owner looked himself: it is off, hold until a later look is back", _look_verdict)):
        action = actions.add_parser(name, help=text)
        action.set_defaults(handler=handler, ok=name == "look-ok")
        if name == "look-answer":
            action.add_argument("file", metavar="FILE", help="the answer: a `Look:` line and `Off:` lines (- for stdin)")
            action.add_argument("--by", required=True, metavar="LANE", help="the lane that looked")
        if name in ("look-judge", "look-answer"):
            action.add_argument("--lane", default="", metavar="LANE",
                                help="the lane whose work is on the screen (default: the one that finished the latest task)")
        if name == "look-judge":
            action.add_argument("--no-capture", action="store_true", help="use the shots that are there")
        if name in ("look-ok", "look-off"):
            action.add_argument("--note", default="", help="a short note kept with the verdict")
    for action in (refs, *(actions.choices[name] for name in ("look", "look-request", "look-judge", "look-answer",
                                                              "look-ok", "look-off"))):
        action.add_argument("--seal", default="", metavar="ID", help="a seal's fingerprint (default: the latest with references)")
        if action.prog.endswith((" refs", " look")):
            action.add_argument("--json", action="store_true")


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


# -- channel ---------------------------------------------------------------------------------------


@_problems
def _channel_post(ctx: Any) -> int:
    args = ctx.args
    kind = args.kind or ("status" if args.state else "note")
    if args.lane == channel.OWNER and not _owner_present(ctx, "a post from the owner"):
        return EXIT_USAGE
    made = channel.post(ctx.config.state_dir, at=ctx.services.clock(), lane=args.lane, kind=kind, state=args.state or "",
                        task=args.task, progress=args.progress, text=" ".join(args.text), to=args.to, re=args.re,
                        by=channel.OWNER if args.lane == channel.OWNER else "")
    ctx.say(f"posted {made.id}")
    return EXIT_OK


@_problems
def _channel_read(ctx: Any) -> int:
    args = ctx.args
    posts, bad = channel.read(ctx.config.state_dir, limit=max(1, args.limit), lane=args.lane, kind=args.kind)
    if args.json:
        ctx.say(json.dumps({"posts": [item.to_dict() for item in posts], "unreadable": bad}, indent=2, ensure_ascii=False))
        return EXIT_OK
    if not posts:
        ctx.say("Nothing posted yet (trefoil channel post --lane LANE --state busy \"what you are doing\").")
    for item in posts:
        what = item.state if item.kind == "status" else item.kind
        who = f"{item.lane} (governor)" if item.by == channel.GOVERNOR else item.lane
        extra = "".join(part for part in (f" to {item.to}" if item.to else "", f" re {item.re}" if item.re else "",
                                          f" task {item.task}" if item.task else "",
                                          f" {item.progress}%" if item.progress is not None else ""))
        ctx.say(f"[{item.id}] {item.at.isoformat(timespec='seconds')} {who} {what}{extra}: {item.text}".rstrip(": "))
    if bad:
        ctx.complain(f"trefoil: {bad} line(s) of {channel.CHANNEL_FILE} could not be read and were skipped")
    return EXIT_OK


@_problems
def _channel_board(ctx: Any) -> int:
    found = channel.build(ctx.config, ctx.services.clock())
    ctx.say(json.dumps(found.to_dict(), indent=2, ensure_ascii=False) if ctx.args.json else channel.render_text(found))
    return EXIT_OK


def _page(ctx: Any, settings: channel.ChannelSettings) -> str:
    now = ctx.services.clock()
    found = channel.build(ctx.config, now, settings)
    scores = scoring.load_settings(ctx.config)
    waiting = feedback.needs_owner(feedback.load(ctx.config.state_dir), now, feedback.load_settings(ctx.config))
    extra = [scoring.render_html_section(crewhooks.score_board(ctx.config, now, scores), scores)]
    if waiting:
        extra.append("<h2>Feedback that needs the owner</h2><ul>" + "".join(
            f"<li>{html.escape(item.claim)}<small>{html.escape(item.reporter)} about {html.escape(item.subject)}, "
            f"{html.escape(item.severity)}: {html.escape(reason)}</small></li>" for item, reason in waiting) + "</ul>")
    drifted = [row for row in entropy.load_log(ctx.config.state_dir).rows
               if row.get("event") == "measure" and row.get("level") == "high"][-5:]
    if drifted:
        extra.append("<h2>Goal drift (entropy)</h2><ul>" + "".join(
            f"<li>task {html.escape(str(row.get('task') or '?'))} on {html.escape(str(row.get('lane') or '?'))}: entropy "
            f"{html.escape(str(row.get('entropy')))}<small>lost: "
            f"{html.escape(', '.join(str(item) for item in row.get('lost') or []) or 'see trefoil entropy check')}</small></li>"
            for row in reversed(drifted)) + "</ul>")
    try:
        looks = [state for state in crewhooks.look_gate(ctx.config).states.values() if state.held]
    except Exception:  # noqa: BLE001 - the page is still written without this section
        looks = []
    if looks:
        extra.append("<h2>The look is off</h2><ul>" + "".join(
            f"<li>{html.escape(state.summary(limit=3))}<small>releases under this request are held; "
            f"trefoil entropy look-ok or look-off</small></li>" for state in looks) + "</ul>")
    return channel.render_html(found, settings=settings, project=ctx.config.root.name, extra=extra)


@_problems
def _channel_html(ctx: Any) -> int:
    args = ctx.args
    settings = channel.load_settings(ctx.config)
    if args.watch is not None and (not math.isfinite(args.watch) or args.watch <= 0 or args.file == "-"):
        ctx.complain("trefoil: --watch needs a file and a number of seconds above 0")
        return EXIT_USAGE
    if args.file == "-":
        ctx.say(_page(ctx, settings).rstrip("\n"))
        return EXIT_OK
    target = Path(args.file)
    target = target if target.is_absolute() else Path.cwd() / target
    sleep = ctx.services.sleep or time.sleep
    count = 0
    try:
        while True:
            _write_whole(target, _page(ctx, settings))
            count += 1
            if args.watch is None or (args.times is not None and count >= args.times):
                break
            sleep(args.watch)
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        ctx.complain(f"trefoil: cannot write {target}: {exc}")
        return EXIT_PROBLEMS
    ctx.say(f"wrote {target}" + (f" {count} time(s)" if args.watch is not None else ""))
    return EXIT_OK


def _write_whole(target: Path, text: str) -> None:
    """Write beside the file and rename, so a phone that reads mid-write never sees half a page."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    partial.write_text(text, encoding="utf-8", newline="\n")
    os.replace(partial, target)


@_problems
def _channel_serve(ctx: Any) -> int:
    args = ctx.args
    settings = channel.load_settings(ctx.config)
    port = settings.port if args.port is None else args.port
    token = ""
    if not channel.is_loopback(args.host):
        token = os.environ.get(TOKEN_ENV, "") or secrets.token_urlsafe(18)
    try:
        server = channel.make_server(
            args.host, port, lambda: _page(ctx, settings),
            lambda: json.dumps(channel.build(ctx.config, ctx.services.clock(), settings).to_dict(), ensure_ascii=False),
            token)
    except OSError as exc:
        ctx.complain(f"trefoil: cannot listen on {args.host}:{port}: {exc}")
        return EXIT_PROBLEMS
    host, bound = server.server_address[:2]
    shown = f"[{host}]" if ":" in str(host) else host
    ctx.say(f"Crew channel, read-only: http://{shown}:{bound}/" + (f"?t={token}" if token else ""))
    if token:
        ctx.say("Anyone on that network who has this address can read the page. It is plain HTTP: use it only on a "
                "network you trust. Ctrl+C stops it.")
    else:
        ctx.say("Only this machine can open it. Ctrl+C stops it.")
    try:
        if args.requests is not None:
            for _ in range(max(0, args.requests)):
                server.handle_request()
        else:
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return EXIT_OK


def _owner_present(ctx: Any, what: str) -> bool:
    """The owner's voice (a rating, a final verdict, a post as the owner) is taken only from an
    interactive terminal. It keeps a script or an agent's non-interactive shell from speaking
    as the owner; it is a speed bump, not a proof of identity."""
    if ctx.interactive():
        return True
    ctx.complain(f"trefoil: {what} is taken only at an interactive terminal")
    return False


# -- score -----------------------------------------------------------------------------------------


@_problems
def _score_board(ctx: Any) -> int:
    settings = scoring.load_settings(ctx.config)
    board = crewhooks.score_board(ctx.config, ctx.services.clock(), settings)
    ctx.say(json.dumps(board.to_dict(), indent=2) if ctx.args.json else scoring.render_text(board, settings))
    return EXIT_OK


@_problems
def _score_why(ctx: Any) -> int:
    args = ctx.args
    settings = scoring.load_settings(ctx.config)
    evidence, _ = crewhooks.gather(ctx.config, settings)
    mine = [item for item in evidence if args.subject in (item.subject, item.lane)
            and (not args.dimension or item.dimension == args.dimension)]
    if not mine:
        ctx.say(f"No evidence about {args.subject}" + (f" on {args.dimension}" if args.dimension else "") + " yet.")
        return EXIT_OK
    for item in sorted(mine, key=lambda entry: entry.at, reverse=True)[:max(1, args.limit)]:
        ctx.say(f"{item.at.isoformat(timespec='minutes')} {settings.label(item.dimension)} {item.value * 100:.0f} "
                f"(weight {item.weight:g}, {item.source or 'unknown source'}): {item.why}")
    return EXIT_OK


@_problems
def _score_rate(ctx: Any) -> int:
    args = ctx.args
    if not 0 <= args.rating <= 10:
        raise scoring.ScoreError("a rating is a number from 0 to 10")
    if not _owner_present(ctx, "the owner's rating"):
        return EXIT_USAGE
    settings = scoring.load_settings(ctx.config)
    made = scoring.record(ctx.config.state_dir, at=ctx.services.clock(), lane=args.lane, model=args.model,
                          dimension=args.dimension, value=args.rating / 10, weight=settings.owner_weight,
                          source=scoring.OWNER, why=args.why, task=args.task)
    ctx.say(f"rated {made.subject} {args.rating:g}/10 on {settings.label(made.dimension)}")
    return EXIT_OK


@_problems
def _score_usage(ctx: Any) -> int:
    args = ctx.args
    made = scoring.record_usage(ctx.config.state_dir, at=ctx.services.clock(), lane=args.lane, tokens=args.tokens,
                                model=args.model, task=args.task, category=args.category, good=args.good)
    ctx.say(f"recorded {made.tokens} tokens for {made.lane}")
    return EXIT_OK


# -- feedback --------------------------------------------------------------------------------------


@_problems
def _feedback_report(ctx: Any) -> int:
    args = ctx.args
    made = feedback.report(ctx.config.state_dir, at=ctx.services.clock(), reporter=args.reporter, subject=args.subject,
                           kind=args.kind, severity=args.severity, claim=" ".join(args.claim), evidence=args.evidence,
                           correction=args.fix, task=args.task, subject_model=args.model)
    ctx.say(f"report {made.id} filed; a lane other than {made.reporter} and {made.subject}, or the owner, judges it: "
            f"trefoil feedback judge {made.id} valid|invalid|unclear --by LANE --why \"...\"")
    return EXIT_OK


def _report_line(item: feedback.Report) -> str:
    settled = f" by the {item.settled_by}" if item.settled_by else ""
    task = f" task {item.task}" if item.task else ""
    return (f"[{item.id}] {item.status}{settled}: {item.reporter} about {item.subject}{task}, "
            f"{item.severity} {item.kind.replace('_', ' ')}: {item.claim}")


@_problems
def _feedback_list(ctx: Any) -> int:
    book = feedback.load(ctx.config.state_dir)
    reports = [item for item in book.reports if not ctx.args.open or item.status not in ("valid", "invalid")]
    if ctx.args.json:
        ctx.say(json.dumps({"reports": [item.to_dict() for item in reports], "unreadable": book.unreadable}, indent=2))
        return EXIT_OK
    if not reports:
        ctx.say("No report" + (" is open." if ctx.args.open else " has been filed."))
    for item in reports:
        ctx.say(_report_line(item))
        for verdict in item.verdicts:
            ctx.say(f"    {verdict.verdict} by {verdict.by}" + (f": {verdict.why}" if verdict.why else ""))
    if book.unreadable:
        ctx.complain(f"trefoil: {book.unreadable} line(s) of {feedback.FEEDBACK_FILE} could not be read and were skipped")
    return EXIT_OK


@_problems
def _feedback_judge(ctx: Any) -> int:
    args = ctx.args
    if args.by == feedback.RECORD:
        raise feedback.FeedbackError("only the governor's own record gives a verdict as `record`")
    if args.by == feedback.OWNER and not _owner_present(ctx, "the owner's verdict"):
        return EXIT_USAGE
    found = feedback.judge(ctx.config.state_dir, args.id, args.verdict, at=ctx.services.clock(), by=args.by, why=args.why)
    ctx.say(_report_line(found))
    return EXIT_OK


@_problems
def _feedback_inbox(ctx: Any) -> int:
    book = feedback.load(ctx.config.state_dir)
    waiting = feedback.needs_owner(book, ctx.services.clock(), feedback.load_settings(ctx.config))
    numbers = feedback.stats(book)
    if not waiting:
        ctx.say("Nothing needs you." + (f" {numbers.settled_without_owner} report(s) were settled without you."
                                        if numbers.settled_without_owner else ""))
        return EXIT_OK
    for item, reason in waiting:
        ctx.say(_report_line(item))
        ctx.say(f"    why you: {reason}")
        if item.evidence:
            ctx.say(f"    look at: {item.evidence}")
    ctx.say(f"{len(waiting)} report(s) need you; {numbers.settled_without_owner} were settled without you.")
    return EXIT_OK


@_problems
def _feedback_stats(ctx: Any) -> int:
    numbers = feedback.stats(feedback.load(ctx.config.state_dir))
    if ctx.args.json:
        ctx.say(json.dumps(numbers.to_dict(), indent=2))
        return EXIT_OK
    ctx.say(f"{numbers.total} report(s): {numbers.settled_without_owner} settled without the owner, "
            f"{numbers.settled_by_owner} by the owner, {numbers.open} not settled")
    for entry in numbers.reporters:
        reliable = f", reliability {entry.reliability * 100:.0f}%" if entry.reliability is not None else ""
        ctx.say(f"reporter {entry.lane}: {entry.valid} right, {entry.invalid} wrong, {entry.pending} pending{reliable}")
    for entry in numbers.subjects:
        kinds = ", ".join(f"{count} {kind.replace('_', ' ')}" for kind, count in sorted((entry.by_kind or {}).items()))
        ctx.say(f"about {entry.lane}: {entry.confirmed} confirmed" + (f" ({kinds})" if kinds else "")
                + f", {entry.cleared} cleared")
    for entry in numbers.judges:
        ctx.say(f"judge {entry.lane}: {entry.upheld} upheld, {entry.overturned} overturned")
    return EXIT_OK


@_problems
def _feedback_digest(ctx: Any) -> int:
    lines = feedback.digest(feedback.load(ctx.config.state_dir), ctx.args.lane, max(1, ctx.args.limit))
    if not lines:
        ctx.say(f"No confirmed mistake is recorded for {ctx.args.lane}.")
    for line in lines:
        ctx.say(f"- {line}")
    return EXIT_OK


# -- entropy ---------------------------------------------------------------------------------------


def _brief_at(ctx: Any) -> tuple[Path, str, dict[str, Any]]:
    """``(folder, brief text, front matter)`` for a task folder or a brief file."""
    from trefoil.governor import load_governor_settings
    from trefoil.seats import split_front_matter

    target = Path(ctx.args.folder)
    if not target.is_absolute():
        target = Path.cwd() / target if (Path.cwd() / target).exists() else ctx.config.root / target
    names = [target] if target.is_file() else [target / name for name in load_governor_settings(ctx.config).brief_files]
    for path in names:
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            continue
        try:
            front = split_front_matter(text)[0] or {}
        except Exception:  # noqa: BLE001 - a brief with broken front matter is still measured as text
            front = {}
        if not ownerwords.quoted_request(text):
            raise entropy.EntropyError(f"{path} carries no \"Owner's request, verbatim:\" line, so there is nothing to "
                                       f"measure it against")
        return path.parent, text, dict(front)
    raise entropy.EntropyError(f"no brief found at {target}")


def _measured(ctx: Any) -> tuple[Path, str, dict[str, Any], entropy.Assessment, entropy.Gate]:
    folder, text, card = _brief_at(ctx)
    gate = crewhooks.entropy_gate(ctx.config)
    return folder, text, card, entropy.assess_task(text, card, folder, ctx.args.lane, gate), gate


def _state_line(item: entropy.State) -> str:
    share = f" {round(item.share * 100)}%" if item.share is not None else ""
    reason = f" ({item.reason})" if item.reason else ""
    hard = " (hard)" if item.criterion.hard else ""
    return f"  {item.criterion.id}{hard}: {item.state}{share}{reason}  {ownerwords.normalize(item.criterion.text)[:90]}"


@_problems
def _entropy_criteria(ctx: Any) -> int:
    args = ctx.args
    seals, problems = ownerwords.load_seals(ctx.config.state_dir)
    for problem in problems:
        ctx.complain(f"trefoil: {problem}")
    chosen = [item for item in seals if item.id.startswith(args.seal) or item.id.startswith("sha256:" + args.seal)] \
        if args.seal else list(seals[-1:])
    if len(chosen) != 1:
        raise entropy.EntropyError("no such seal" if args.seal else "the owner has sealed no words yet (`trefoil seal`)")
    [seal] = chosen
    if args.set_file:
        if not _owner_present(ctx, "the owner's own list of criteria"):
            return EXIT_USAGE
        try:
            listed = entropy.parse_criteria(Path(args.set_file).read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError) as exc:
            raise entropy.EntropyError(f"cannot read {args.set_file}: {exc}") from exc
        entropy.set_criteria(ctx.config.state_dir, seal.id, listed, at=ctx.services.clock())
    criteria, source = entropy.criteria_for(seal.text, entropy._owner_criteria(ctx.config.state_dir), {seal.id: seal.text})
    if args.json:
        ctx.say(json.dumps({"seal": seal.id, "source": source, "criteria": [
            {"id": item.id, "text": item.text, "hard": item.hard} for item in criteria]}, ensure_ascii=False, indent=2))
        return EXIT_OK
    ctx.say(f"{seal.id}: {len(criteria)} criteria, " + ("the owner's own list" if source == "owner" else
            "a first reading of his words (replace it with --set FILE)"))
    for item in criteria:
        ctx.say(f"  {item.id}{' (hard)' if item.hard else ''}: {item.text}")
    return EXIT_OK


@_problems
def _entropy_check(ctx: Any) -> int:
    folder, text, card, found, gate = _measured(ctx)
    held = entropy.release_check(text, card, folder, ctx.args.lane, gate, str(ctx.args.folder))
    would_hold = held is not None and held[0] == "hold"
    if getattr(ctx.args, "json", False):
        ctx.say(json.dumps({
            "level": found.level, "entropy": found.entropy, "basis": found.basis, "threshold": found.threshold,
            "words_entropy": found.words_entropy, "by": found.by, "confirmed": found.confirmed, "held": would_hold,
            "criteria_from": found.source, "threshold_fitted": gate.fitted, "notes": list(found.notes),
            "criteria": [{"id": item.criterion.id, "hard": item.criterion.hard, "state": item.state, "share": item.share,
                          "reason": item.reason, "text": item.criterion.text} for item in found.states],
        }, ensure_ascii=False, indent=2))
        return EXIT_PROBLEMS if would_hold else EXIT_OK
    number = "not measured" if found.entropy is None else f"{found.entropy:.2f}"
    basis = {"marks": f"marks by {found.by}", "words": "shared wording"}.get(found.basis, "")
    ctx.say(f"entropy: {number} ({found.level}" + (f", from {basis}" if basis else "") + ")")
    if found.reason:
        ctx.say(f"  {found.reason}")
    if found.basis == "words":
        ctx.say(f"  held at {found.threshold:.2f}: " + (gate.fit or "the default"))
    for item in found.states:
        ctx.say(_state_line(item))
    for note in found.notes:
        ctx.say(f"  note: {note}")
    if found.confirmed:
        ctx.say("the owner confirmed this brief; it is released")
    elif held is not None:
        ctx.say(held[1])
    return EXIT_PROBLEMS if would_hold else EXIT_OK


def _result_text(ctx: Any) -> str:
    if not ctx.args.result:
        return ""
    try:
        return Path(ctx.args.result).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise entropy.EntropyError(f"cannot read {ctx.args.result}: {exc}") from exc


def _request(ctx: Any, by: str = "") -> tuple[Path, str, str]:
    folder, text, _card = _brief_at(ctx)
    words = ownerwords.quoted_request(text) or ""
    gate = crewhooks.entropy_gate(ctx.config)
    criteria, _source = entropy.criteria_for(words, gate.owner_lists, gate.sealed)
    words = gate.sealed.get(ownerwords.fingerprint(words), words)
    if not criteria:
        raise entropy.EntropyError("the owner's words give no criteria to mark")
    return folder, text, entropy.request_text(words, criteria, text, _result_text(ctx), by)


@_problems
def _entropy_request(ctx: Any) -> int:
    folder, _text, request = _request(ctx)
    _write_whole(folder / entropy.REQUEST_FILE, request)
    ctx.say(f"wrote {folder / entropy.REQUEST_FILE}; another lane answers it in {entropy.CHECK_FILE}")
    return EXIT_OK


@_problems
def _entropy_judge(ctx: Any) -> int:
    settings = entropy.load_settings(ctx.config)
    if settings.judge_command and ctx.args.lane and ctx.args.lane == settings.judge_lane:
        raise entropy.EntropyError(f"the judge is {settings.judge_lane}, the lane that does this task; "
                                   f"a lane does not mark its own work")
    folder, text, request = _request(ctx, settings.judge_lane)
    answer = entropy.judge(settings, request, cwd=folder)
    kept = entropy.write_goal_check(folder, text, settings.judge_lane, answer)
    ctx.say(f"{settings.judge_lane} marked {len(kept.marks)} criteria; kept as {folder / entropy.CHECK_FILE}")
    return _entropy_check(ctx)


@_problems
def _entropy_verdict(ctx: Any) -> int:
    consistent = ctx.args.consistent
    folder, _text, _card, found, _gate = _measured(ctx)
    if not _owner_present(ctx, "the owner's comparison of goal and brief"):
        return EXIT_USAGE
    entropy.record_confirm(ctx.config.state_dir, found, at=ctx.services.clock(), consistent=consistent, note=ctx.args.note)
    if found.basis == "marks" and found.by:  # his verdict judges the lane that marked it, too
        crewhooks.reviewer_checked(ctx.config, found.by, found.level != "high", consistent, "goal check", ctx.services.clock())
    if consistent:
        ctx.say(f"confirmed: the brief in {folder} agrees with the owner's request; the governor releases it")
    else:
        ctx.say(f"recorded as drifted: the brief in {folder} stays held until it is repaired or checked again")
    return EXIT_OK


@_problems
def _entropy_calibrate(ctx: Any) -> int:
    settings = entropy.load_settings(ctx.config)
    book = feedback.load(ctx.config.state_dir)
    reported = [item.task for item in book.reports if item.kind == "goal_drift" and item.status == "valid" and item.task]
    found = entropy.samples(entropy.load_log(ctx.config.state_dir), reported)
    fit = entropy.calibrate(found, settings)
    by_source: dict[str, int] = {}
    for item in found:
        by_source[item.source] = by_source.get(item.source, 0) + 1
    if ctx.args.json:
        ctx.say(json.dumps({"threshold": fit.threshold, "basis": fit.basis, "labelled": fit.labelled, "drifted": fit.drifted,
                            "false_alarms": fit.false_alarms, "misses": fit.misses, "reason": fit.reason,
                            "labels_from": by_source, "default": settings.hold_at}, indent=2))
        return EXIT_OK
    ctx.say(f"hold threshold: {fit.threshold:.2f} ({fit.basis})")
    ctx.say(f"  {fit.reason}")
    if found:
        ctx.say("  labels: " + ", ".join(f"{count} from {name}" for name, count in sorted(by_source.items())))
    return EXIT_OK


# -- the look against the owner's references (CREW.md section 6) -----------------------------------


def _look_seal(ctx: Any, need_references: bool = True) -> tuple[ownerwords.Seal, lookcheck.ReferenceSet | None]:
    """The seal the command is about: ``--seal``, else the latest one with references, else
    (where references are not needed yet) the latest seal."""
    seals, problems = ownerwords.load_seals(ctx.config.state_dir)
    for problem in problems:
        ctx.complain(f"trefoil: {problem}")
    sealed = lookcheck.load_references(ctx.config.state_dir)
    wanted = ctx.args.seal
    if wanted:
        chosen = [item for item in seals if item.id.startswith(wanted) or item.id.startswith("sha256:" + wanted)]
        if len(chosen) != 1:
            raise entropy.EntropyError("no such seal")
    else:
        chosen = [item for item in seals if item.id in sealed][-1:] or ([] if need_references else list(seals[-1:]))
        if not chosen and not seals:
            raise entropy.EntropyError("the owner has sealed no words yet (`trefoil seal`)")
    if not chosen or (need_references and chosen[0].id not in sealed):
        raise entropy.EntropyError("the owner sealed no references for these words (`trefoil entropy refs --add FILE ...`)")
    return chosen[0], sealed.get(chosen[0].id)


def _look_state(ctx: Any, references: lookcheck.ReferenceSet) -> tuple[lookcheck.LookState, lookcheck.LookGate]:
    gate = crewhooks.look_gate(ctx.config)
    state = gate.states.get(references.seal) or lookcheck.state_for(
        references, entropy.load_log(ctx.config.state_dir).rows, gate.settings, gate.line)
    return state, gate


@_problems
def _look_refs(ctx: Any) -> int:
    args = ctx.args
    changing = bool(args.add or args.clear)
    seal, found = _look_seal(ctx, need_references=not changing)
    if changing:
        if args.add and args.clear:
            raise entropy.EntropyError("--add and --clear do not go together")
        if not _owner_present(ctx, "the owner's references"):
            return EXIT_USAGE
        found = lookcheck.seal_references(ctx.config.state_dir, ctx.config.root, seal.id, args.add, at=ctx.services.clock(),
                                          note=args.note, keep=not (args.replace or args.clear))
    checked = lookcheck.verify(ctx.config.root, found) if found is not None else []
    if args.json:
        ctx.say(json.dumps({"seal": seal.id, "references": found.id if found else "", "items": [
            {"id": item.id, "path": item.path, "kind": item.kind, "bytes": item.bytes, "note": item.note, "state": state}
            for item, state in checked]}, ensure_ascii=False, indent=2))
    elif not checked:
        ctx.say(f"{seal.id}: no references are sealed for these words")
    else:
        ctx.say(f"{seal.id}: {len(checked)} reference{'s' if len(checked) != 1 else ''} sealed ({found.id})")
        for item, state in checked:
            ctx.say(f"  {item.id} ({item.kind}, {state}): {item.path}" + (f" - {item.note}" if item.note else ""))
    spoiled = [item.id for item, state in checked if state != "ok"]
    if spoiled:
        ctx.complain(f"trefoil: {', '.join(spoiled)} no longer what the owner sealed; no look is taken until he seals "
                     f"them again (`trefoil entropy refs --add FILE ... --replace`)")
    return EXIT_PROBLEMS if spoiled else EXIT_OK


@_problems
def _look_show(ctx: Any) -> int:
    _seal, found = _look_seal(ctx)
    state, gate = _look_state(ctx, found)
    held = state.held and gate.settings.check == "hold"
    if getattr(ctx.args, "json", False):
        ctx.say(json.dumps({"level": state.level, "look": state.closeness, "best_before": state.best, "by": state.by,
                            "off": list(state.off), "line": state.line, "owner": state.owner, "held": held, "due": state.due,
                            "line_rests_on": gate.fit, "notes": list(state.notes)}, ensure_ascii=False, indent=2))
        return EXIT_PROBLEMS if held else EXIT_OK
    number = "not compared yet" if state.closeness is None else f"{state.closeness:.2f}"
    ctx.say(f"look: {number} ({state.level}" + (f", by {state.by}" if state.by else "") + ")")
    ctx.say(f"  held below {state.line:.2f}: " + (gate.fit or "the default"))
    if state.best is not None:
        ctx.say(f"  the best before: {state.best:.2f}")
    if state.reason:
        ctx.say(f"  {state.reason}")
    for line in state.off:
        ctx.say(f"  off: {line}")
    for note in state.notes:
        ctx.say(f"  note: {note}")
    if state.due:
        ctx.say(f"  {state.due} task{'s' if state.due != 1 else ''} finished under this request since anybody looked")
    if state.owner:
        ctx.say("the owner looked himself: " + ("it is what he wants; releases go on" if state.owner == "ok" else
                                                "it is off; releases are held until a later look is back"))
    elif held:
        ctx.say("releases under this request are held until a later look is back above the line "
                "(`trefoil entropy look-judge`) or the owner has looked himself (`trefoil entropy look-ok`)")
    return EXIT_PROBLEMS if held else EXIT_OK


def _look_material(ctx: Any, by: str = "") -> tuple[ownerwords.Seal, lookcheck.ReferenceSet, tuple[lookcheck.Shot, ...], str]:
    seal, found = _look_seal(ctx)
    settings = lookcheck.load_settings(ctx.config)
    spoiled = [f"{item.id} ({item.path}) is {state}" for item, state in lookcheck.verify(ctx.config.root, found) if state != "ok"]
    if spoiled:
        raise entropy.EntropyError(f"{'; '.join(spoiled)}: not what the owner sealed any more, so no look is taken "
                                   f"(`trefoil entropy refs`)")
    shots = lookcheck.find_shots(ctx.config.root, settings)
    if not shots:
        raise entropy.EntropyError(f"there are no shots of the present work under {', '.join(settings.shots)} "
                                   f"([entropy.look] shots; [entropy.look] capture can make them)")
    return seal, found, shots, lookcheck.request_text(seal.text, found, shots, ctx.config.root, by)


def _look_keep(ctx: Any, found: lookcheck.ReferenceSet, shots: tuple[lookcheck.Shot, ...], answer: str, by: str) -> int:
    parsed = lookcheck.parse_answer(answer)
    now = ctx.services.clock()
    work_lane = ctx.args.lane or _look_state(ctx, found)[0].work_lane
    row = lookcheck.record_look(ctx.config.state_dir, found, shots, parsed, at=now, by=by, work_lane=work_lane)
    if row["counted"]:
        crewhooks.look_recorded(ctx.config, row, now)
        ctx.say(f"{by} scored the look {parsed.closeness:.2f} on {len(shots)} shot{'s' if len(shots) != 1 else ''}; recorded")
    else:
        ctx.complain(f"trefoil: recorded but not counted: {row['why_not']}")
    return _look_show(ctx)


@_problems
def _look_request(ctx: Any) -> int:
    _seal, _found, shots, request = _look_material(ctx)
    target = ctx.config.root / lookcheck.REQUEST_FILE
    _write_whole(target, request)
    ctx.say(f"wrote {target} ({len(shots)} shots); another lane answers it, and "
            f"`trefoil entropy look-answer FILE --by LANE` records the answer")
    return EXIT_OK


@_problems
def _look_judge(ctx: Any) -> int:
    settings = lookcheck.load_settings(ctx.config)
    judge = lookcheck.judge_settings(ctx.config, settings)
    if not judge.judge_command:
        lookcheck.judge(judge, "")  # says what is missing
    if not ctx.args.no_capture:
        lookcheck.capture(ctx.config.root, settings)
    _seal, found, shots, request = _look_material(ctx, judge.judge_lane)
    return _look_keep(ctx, found, shots, lookcheck.judge(judge, request, cwd=ctx.config.root), judge.judge_lane)


@_problems
def _look_answer(ctx: Any) -> int:
    _seal, found, shots, _request = _look_material(ctx)
    try:
        answer = sys.stdin.read() if ctx.args.file == "-" else Path(ctx.args.file).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise entropy.EntropyError(f"cannot read {ctx.args.file}: {exc}") from exc
    return _look_keep(ctx, found, shots, answer, ctx.args.by)


@_problems
def _look_verdict(ctx: Any) -> int:
    _seal, found = _look_seal(ctx)
    state, _gate = _look_state(ctx, found)
    if not _owner_present(ctx, "the owner's own look at the work"):
        return EXIT_USAGE
    now = ctx.services.clock()
    lookcheck.record_verdict(ctx.config.state_dir, state, at=now, ok=ctx.args.ok, note=ctx.args.note)
    if state.by and state.checked_level and not state.owner:  # his look judges the lane that looked before him, too
        crewhooks.reviewer_checked(ctx.config, state.by, state.checked_level != "high", ctx.args.ok, "look check", now)
    if ctx.args.ok:
        ctx.say("recorded: the present look is what the owner wants; releases under this request go on, and it is the "
                "baseline for later looks")
    else:
        ctx.say("recorded as off: releases under this request are held until a later look by another lane is back above the line")
    return EXIT_OK
