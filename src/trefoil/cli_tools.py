"""Commands for the crystallizer, the tool registry and the MCP server."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from trefoil.config import load_extension_table
from trefoil.crystallizer import classify
from trefoil.crystallizer.mining import mine, skipped_actions
from trefoil.crystallizer.registry import DISABLED, ENABLED, PROPOSED, Registry, Tool
from trefoil.crystallizer.settings import CrystallizerSettings
from trefoil.crystallizer.tools import SubprocessExecutor, replay
from trefoil.crystallizer.transcripts import find_transcripts, read_sessions
from trefoil.exitcodes import EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE


def register(commands: Any) -> None:
    crystallize = commands.add_parser("crystallize", help="turn repeated command sequences from transcripts into tools")
    actions = crystallize.add_subparsers(dest="crystallize_command", required=True, metavar="ACTION")
    mining = actions.add_parser("mine", help="read transcripts, propose tools and replay-test them")
    mining.add_argument("paths", nargs="*", metavar="PATH", help="transcript files or folders (default: [crystallizer] transcripts)")
    mining.add_argument("--json", action="store_true", help="machine-readable output")
    mining.set_defaults(handler=_mine)
    replaying = actions.add_parser("replay", help="run the replay tests of one tool or of all tools")
    replaying.add_argument("name", nargs="?", metavar="NAME")
    replaying.set_defaults(handler=_replay)
    savings = actions.add_parser("savings", help="report estimated tokens saved per tool and in total")
    savings.add_argument("--json", action="store_true", help="machine-readable output")
    savings.set_defaults(handler=_savings)

    tools = commands.add_parser("tools", help="list, approve, disable, retire and review crystallized tools")
    tool_actions = tools.add_subparsers(dest="tools_command", required=True, metavar="ACTION")
    listing = tool_actions.add_parser("list", help="list tools by domain")
    listing.add_argument("--all", action="store_true", help="include retired tools")
    listing.add_argument("--json", action="store_true", help="machine-readable output")
    listing.set_defaults(handler=_list)
    show = tool_actions.add_parser("show", help="print one tool: its steps, inputs and evidence")
    show.add_argument("name", metavar="NAME")
    show.set_defaults(handler=_show)
    approve = tool_actions.add_parser("approve", help="enable a tool after showing what it runs")
    approve.add_argument("name", metavar="NAME")
    approve.add_argument("--yes", action="store_true", help="enable without asking (you have read the steps)")
    approve.set_defaults(handler=_approve)
    disable = tool_actions.add_parser("disable", help="stop serving a tool; it can be approved again")
    disable.add_argument("name", metavar="NAME")
    disable.set_defaults(handler=_disable)
    retire = tool_actions.add_parser("retire", help="retire a tool for good; it is never served or proposed again")
    retire.add_argument("name", metavar="NAME")
    retire.set_defaults(handler=_retire)
    review = tool_actions.add_parser("review", help="flag tools that are unused, duplicate or not needed by the newest model")
    review.set_defaults(handler=_review)

    mcp = commands.add_parser("mcp", help="the shared MCP server for Claude Code, Codex and Gemini CLI")
    mcp_actions = mcp.add_subparsers(dest="mcp_command", required=True, metavar="ACTION")
    serve = mcp_actions.add_parser("serve", help="serve enabled tools over stdio")
    serve.add_argument("--domain", help="serve only this domain's tools")
    serve.set_defaults(handler=_serve)
    config = mcp_actions.add_parser("config", help="print the server entry to add to a CLI's MCP settings")
    config.set_defaults(handler=_mcp_config)


def _settings(ctx: Any) -> CrystallizerSettings:
    return CrystallizerSettings.from_table(load_extension_table(ctx.config.root, "crystallizer"))


def _archived_transcripts(ctx: Any) -> list[Path]:
    """With ``[sessions]`` set, the archive's Claude Code and Codex copies are read too, so
    sessions whose originals were moved still count (a session read twice counts once)."""
    if not load_extension_table(ctx.config.root, "sessions"):
        return []
    from trefoil import sessions

    archive = sessions.load_settings(ctx.config).archive_dir
    return [archive / vendor for vendor in ("claude", "codex") if (archive / vendor).is_dir()]


def _registry(ctx: Any) -> Registry:
    return Registry(ctx.config.db_path, ctx.config.state_dir / "tools", clock=ctx.services.clock)


# -- crystallize ------------------------------------------------------------------------------


def _mine(ctx: Any) -> int:
    settings = _settings(ctx)
    if ctx.args.paths:
        paths = [Path(raw) for raw in ctx.args.paths]
        missing = [str(path) for path in paths if not path.expanduser().exists()]
        if missing:
            ctx.complain("no such transcript file or folder: " + ", ".join(missing))
            return EXIT_USAGE
    else:
        paths = [Path(raw) if Path(raw).expanduser().is_absolute() else ctx.config.root / raw for raw in settings.transcripts]
        paths += _archived_transcripts(ctx)
    files = find_transcripts(paths)
    sessions, notes = read_sessions(files)
    skipped = skipped_actions(sessions)
    registry = _registry(ctx)
    recorded = registry.record(mine(sessions, settings.mining), settings.auto_enable_read_only) if sessions else []
    if sessions:
        registry.note_models(sessions)
    redacted = sum(session.redactions for session in sessions)
    if ctx.args.json:
        ctx.say(
            json.dumps(
                {
                    "files": len(files),
                    "sessions": len(sessions),
                    "redactions": redacted,
                    "skipped": notes,
                    "unmineable": skipped,
                    "tools": [
                        {**_summary(item.tool), "new": item.new, "replay_problems": item.replay.problems} for item in recorded
                    ],
                },
                indent=2,
            )
        )
        return EXIT_OK
    vendors = ", ".join(f"{sum(1 for s in sessions if s.vendor == vendor)} {vendor}" for vendor in sorted({s.vendor for s in sessions}))
    ctx.say(f"Read {len(sessions)} session(s) with shell commands from {len(files)} file(s){f' ({vendors})' if vendors else ''}.")
    ctx.say(f"Redacted {redacted} secret-like value(s) before analysis.")
    for reason, count in skipped.items():
        ctx.say(f"Not mineable ({reason}): {count}")
    for note in notes:
        ctx.say(f"skipped {note}")
    if not recorded:
        ctx.say("No sequence repeats often enough to propose a tool.")
        return EXIT_OK
    ctx.say("")
    for item in recorded:
        tool = item.tool
        ctx.say(
            f"{'new  ' if item.new else 'known'}  {tool.name}  [{tool.classification}, {tool.state}]  "
            f"seen {tool.occurrences}x in {tool.sessions} sessions ({', '.join(tool.vendors)})  "
            f"replay {'passed' if item.replay.passed else 'FAILED'}  saves ~{tool.saved_per_use} tokens per use"
        )
        for problem in item.replay.problems:
            ctx.say(f"       replay: {problem}")
    waiting = [item.tool.name for item in recorded if item.tool.state == PROPOSED]
    if waiting:
        ctx.say("")
        ctx.say(f"{len(waiting)} tool(s) wait for your approval. Read one with `trefoil tools show NAME`, enable it with `trefoil tools approve NAME`.")
    return EXIT_OK


def _replay(ctx: Any) -> int:
    registry = _registry(ctx)
    tools = [registry.get(ctx.args.name)] if ctx.args.name else registry.list(states=(PROPOSED, ENABLED, DISABLED))
    if not tools:
        ctx.say("No tools to replay.")
        return EXIT_OK
    failed = 0
    for tool in tools:
        outcome = replay(tool.definition)
        registry.set_replay(tool.name, outcome.passed)
        failed += not outcome.passed
        ctx.say(f"{'PASS' if outcome.passed else 'FAIL'}  {tool.name}  ({outcome.cases} recorded run(s))")
        for problem in outcome.problems:
            ctx.say(f"      {problem}")
    ctx.say(f"{len(tools) - failed} passed, {failed} failed")
    return EXIT_PROBLEMS if failed else EXIT_OK


def _savings(ctx: Any) -> int:
    report = _registry(ctx).savings()
    if ctx.args.json:
        ctx.say(json.dumps(report, indent=2))
        return EXIT_OK
    if not report["tools"]:
        ctx.say("No tools yet. Run `trefoil crystallize mine` first.")
        return EXIT_OK
    width = max(len(row["name"]) for row in report["tools"])
    ctx.say(f"{'tool':<{width}}  before  after  saved/use  uses  saved  seen  would have saved")
    for row in report["tools"]:
        ctx.say(
            f"{row['name']:<{width}}  {row['tokens_before']:>6}  {row['tokens_after']:>5}  {row['saved_per_use']:>9}  "
            f"{row['uses']:>4}  {row['saved']:>5}  {row['seen_in_transcripts']:>4}  {row['would_have_saved']:>16}"
        )
    ctx.say(f"Total saved by actual use: ~{report['total_saved']} tokens.")
    ctx.say(f"Total the mined transcripts would have saved: ~{report['total_would_have_saved']} tokens.")
    ctx.say(f"Method: {report['method']}.")
    return EXIT_OK


# -- tools ------------------------------------------------------------------------------------


def _summary(tool: Tool) -> dict[str, Any]:
    return {
        "name": tool.name,
        "domain": tool.domain,
        "classification": tool.classification,
        "state": tool.state,
        "replay_passed": tool.replay_passed,
        "uses": tool.uses,
        "occurrences": tool.occurrences,
        "sessions": tool.sessions,
        "vendors": list(tool.vendors),
        "saved_per_use": tool.saved_per_use,
        "steps": tool.commands(),
    }


def _list(ctx: Any) -> int:
    tools = _registry(ctx).list(states=None if ctx.args.all else (PROPOSED, ENABLED, DISABLED))
    if ctx.args.json:
        ctx.say(json.dumps([_summary(tool) for tool in tools], indent=2))
        return EXIT_OK
    if not tools:
        ctx.say("No tools yet. Run `trefoil crystallize mine` first.")
        return EXIT_OK
    domain = None
    for tool in tools:
        if tool.domain != domain:
            domain = tool.domain
            ctx.say(f"{domain}:")
        ctx.say(f"  {tool.name}  [{tool.classification}, {tool.state}]  used {tool.uses}x  {len(tool.definition['steps'])} steps")
    return EXIT_OK


def _describe(ctx: Any, tool: Tool) -> None:
    ctx.say(f"{tool.name}  [{tool.domain}]  {tool.classification}, {tool.state}")
    ctx.say(tool.description)
    ctx.say("Steps:")
    for number, command in enumerate(tool.commands(), start=1):
        ctx.say(f"  {number}. {command}")
    inputs = list(tool.definition["input_schema"].get("properties", {}))
    ctx.say("Inputs: " + (", ".join(inputs) if inputs else "none"))
    if tool.classification == classify.WRITE:
        ctx.say("Why it counts as write:")
        for reason in classify.classify(tool.definition["steps"])[1]:
            ctx.say(f"  - {reason}")
    ctx.say(
        f"Evidence: seen {tool.occurrences}x in {tool.sessions} sessions ({', '.join(tool.vendors)}); "
        f"replay {'passed' if tool.replay_passed else 'failed'} on {len(tool.definition.get('replay', []))} recorded run(s); used {tool.uses}x."
    )


def _show(ctx: Any) -> int:
    _describe(ctx, _registry(ctx).get(ctx.args.name))
    return EXIT_OK


def _approve(ctx: Any) -> int:
    registry = _registry(ctx)
    tool = registry.get(ctx.args.name)
    if tool.state == ENABLED:
        ctx.say(f"{tool.name} is already enabled.")
        return EXIT_OK
    _describe(ctx, tool)
    if not ctx.args.yes and not ctx.confirm(f"Enable {tool.name}? Any agent using the Trefoil MCP server will be able to run these steps."):
        ctx.say("Nothing was changed.")
        return EXIT_OK
    registry.approve(tool.name)
    ctx.say(f"{tool.name} is enabled.")
    return EXIT_OK


def _disable(ctx: Any) -> int:
    tool = _registry(ctx).disable(ctx.args.name)
    ctx.say(f"{tool.name} is disabled.")
    return EXIT_OK


def _retire(ctx: Any) -> int:
    tool = _registry(ctx).retire(ctx.args.name)
    ctx.say(f"{tool.name} is retired.")
    return EXIT_OK


def _review(ctx: Any) -> int:
    settings = _settings(ctx)
    flags = _registry(ctx).review(settings.unused_days, settings.superseded_min_sessions)
    if not flags:
        ctx.say("Nothing to review: no tool is unused, duplicate or superseded.")
        return EXIT_OK
    for flag in flags:
        ctx.say(f"{flag.tool}: {flag.kind}: {flag.message}")
    ctx.say("Nothing was changed. Retire a tool with `trefoil tools retire NAME`.")
    return EXIT_PROBLEMS


# -- mcp --------------------------------------------------------------------------------------


def _serve(ctx: Any) -> int:
    import anyio

    from trefoil import mcp_server  # imported here so other commands do not load the SDK

    settings = _settings(ctx)
    executor = SubprocessExecutor(ctx.config.root, timeout=settings.step_timeout_seconds)
    server = mcp_server.build_server(_registry(ctx), executor, max_tools=settings.mcp_max_tools, domain=ctx.args.domain)
    anyio.run(mcp_server.serve_stdio, server)  # stdout carries the protocol: print nothing here
    return EXIT_OK


def _mcp_config(ctx: Any) -> int:
    args = ["--project", str(ctx.config.root), "mcp", "serve"]
    command = "trefoil"
    if not shutil.which(command):
        repo = Path(__file__).resolve().parents[2]
        command = "uv"
        args = ["run", "--directory", str(repo), "trefoil", *args]
    entry = {"mcpServers": {"trefoil": {"command": command, "args": args}}}
    ctx.say(json.dumps(entry, indent=2))
    return EXIT_OK
