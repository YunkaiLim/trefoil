"""Commands for the arena: small games the lanes write bots for, and what the matches show."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from trefoil.adapters import FakeAdapter
from trefoil.arena import contest, games, market_build, metrics, referee, render_contest, site, store
from trefoil.arena.game import Game
from trefoil.arena.games import market_data
from trefoil.arena.players import BOT, LIVE, BotPlayer, HybridPlayer, LivePlayer, RelayPlayer
from trefoil.arena.store import ArenaSettings
from trefoil.config import load_extension_table
from trefoil.exitcodes import EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE


def register(commands: Any) -> None:
    arena = commands.add_parser("arena", help="games the lanes write bots for; shows how each model plays")
    actions = arena.add_subparsers(dest="arena_command", required=True, metavar="ACTION")
    listing = actions.add_parser("games", help="list the games")
    listing.set_defaults(handler=_games)
    rules = actions.add_parser("rules", help="print a game's rules, as a bot's author reads them")
    rules.add_argument("game", metavar="GAME")
    rules.set_defaults(handler=_rules)
    prepare = actions.add_parser("prepare", help="fill a folder with a lane's task, for a tool you run by hand")
    prepare.add_argument("--game", required=True)
    prepare.add_argument("--lane", required=True, help="the name the bot is recorded under")
    prepare.add_argument("--to", required=True, metavar="FOLDER", help="an empty folder outside the project")
    prepare.set_defaults(handler=_prepare)
    submit = actions.add_parser("submit", help="check and store the bot.py and plan.json from a prepared folder")
    submit.add_argument("--game", required=True)
    submit.add_argument("--lane", required=True)
    submit.add_argument("--from", dest="source", required=True, metavar="FOLDER")
    submit.add_argument("--model", default="", help="the model that wrote it, to record")
    submit.set_defaults(handler=_submit)
    write = actions.add_parser("write", help="ask a lane's CLI to write (or revise) its bot; asks before the call")
    write.add_argument("--game", required=True)
    write.add_argument("--lane", required=True)
    write.add_argument("--model", help="model to request and record (default: lane model)")
    write.set_defaults(handler=_write)
    play = actions.add_parser("play", help="play the stored bots and the baselines; spends no model calls")
    play.add_argument("--game", required=True)
    play.add_argument("--seeds", type=int, metavar="N", help="seeds per table (default: [arena] seeds)")
    play.add_argument("--seed", type=int, metavar="S", help="first seed (default: [arena] seed)")
    play.add_argument("--live", metavar="LANE",
                      help="instead: this lane plays a few matches itself, one call per decision (in a game with "
                           "a banker's seat: one call per day it holds the seat, its written bot the rest)")
    play.add_argument("--live-matches", type=int, metavar="N", help="live matches (default: [arena] live_matches)")
    play.add_argument("--model", help="with --live: model to request (default: lane model)")
    play.set_defaults(handler=_play)
    report = actions.add_parser("report", help="what the recorded matches show, per game and lane")
    report.add_argument("--game", help="only this game")
    report.add_argument("--json", action="store_true", help="machine-readable output")
    report.set_defaults(handler=_report)
    page = actions.add_parser("site", help="write the playground page (one file, no scripts, no network)")
    page.add_argument("--out", metavar="PATH", help="default: .trefoil/arena/playground.html")
    page.set_defaults(handler=_site)
    market = actions.add_parser("market", help="the paper-trading games' data: build it from your own files, look at it")
    steps = market.add_subparsers(dest="market_command", required=True, metavar="STEP")
    step = steps.add_parser("build", help="build this month's pool from price files you supply; downloads nothing")
    step.add_argument("--from", dest="source", required=True, metavar="FOLDER",
                      help="companies.csv, prices/TICKER.csv and optionally fundamentals/TICKER.csv")
    step.add_argument("--edition", required=True, metavar="YYYY-MM", help="the month this pool is for")
    step.set_defaults(handler=_market_build)
    step = steps.add_parser("show", help="what one seed's market is made of (the answer sheet: not for a lane)")
    step.add_argument("--seed", type=int, default=1)
    step.add_argument("--game", default="market")
    step.set_defaults(handler=_market_show)
    render = actions.add_parser("render", help="optional: each lane builds a 3D viewer for one recorded raid match")
    steps = render.add_subparsers(dest="render_command", required=True, metavar="STEP")
    step = steps.add_parser("prepare", help="fill a folder with the viewer task, for a tool you run by hand")
    step.add_argument("--lane", required=True, help="the name the viewer is kept under")
    step.add_argument("--to", required=True, metavar="FOLDER", help="an empty folder outside the project")
    step.set_defaults(handler=_render_prepare)
    step = steps.add_parser("submit", help="read and keep the viewer.html from a prepared folder")
    step.add_argument("--lane", required=True)
    step.add_argument("--from", dest="source", required=True, metavar="FOLDER")
    step.add_argument("--model", default="", help="the model that wrote it, to record")
    step.set_defaults(handler=_render_submit)
    step = steps.add_parser("write", help="ask a lane's CLI for its viewer; needs render_test = true, asks first")
    step.add_argument("--lane", required=True)
    step.add_argument("--model", help="model to request and record (default: lane model)")
    step.set_defaults(handler=_render_write)
    step = steps.add_parser("page", help="write one page that runs every kept viewer side by side")
    step.add_argument("--out", metavar="PATH", help="default: .trefoil/arena/render/compare.html")
    step.set_defaults(handler=_render_page)


def _settings(ctx: Any) -> ArenaSettings:
    return ArenaSettings.from_table(load_extension_table(ctx.config.root, "arena"))


def _game(ctx: Any, name: str) -> Game | None:
    if name not in games.names():
        ctx.complain(f"unknown game '{name}' (games: {', '.join(games.names())})")
        return None
    return games.get(name)


def _lane_name(ctx: Any, name: str) -> bool:
    if store.NAME.fullmatch(name):
        return True
    ctx.complain(f"'{name}' is not a usable lane name (letters, digits, '-' and '_')")
    return False


def _scratch_parent(ctx: Any) -> Path | None:
    """A place for scratch folders outside the project, so a lane never works among its files."""
    parent = Path(tempfile.gettempdir()).resolve()
    if parent.is_relative_to(ctx.config.root):
        parent = ctx.config.root.parent
    if parent.is_relative_to(ctx.config.root):
        ctx.complain("no scratch location outside the project")
        return None
    return parent


def _lane_ready(ctx: Any, name: str, question: str) -> tuple[Any, Any, int]:
    """``(lane, adapter, EXIT_OK)`` once the lane may be called and the owner said yes."""
    lane = ctx.config.lane(name)
    adapter = ctx.services.adapters(ctx.config).get(name)
    if lane is None or adapter is None:
        ctx.complain(f"unknown lane '{name}' (configured lanes: {', '.join(sorted(ctx.config.lanes))})")
        return None, None, EXIT_USAGE
    if not lane.enabled or lane.name in (ctx.queue.holds() if ctx.config.db_path.exists() else {}):
        ctx.complain(f"lane {lane.name} disabled or cooling down")
        return None, None, EXIT_PROBLEMS
    # Every real call spends the owner's subscription, so every real call is asked about first.
    if (lane.requires_approval or not isinstance(adapter, FakeAdapter)) and not ctx.confirm(question):
        ctx.complain("approval required")
        return None, None, EXIT_PROBLEMS
    if adapter.find() is None:
        ctx.complain(f"the {lane.adapter} CLI for lane '{lane.name}' was not found; nothing was run")
        return None, None, EXIT_PROBLEMS
    return lane, adapter, EXIT_OK


def _games(ctx: Any) -> int:
    for name in games.names():
        game = games.get(name)
        ctx.say(f"{name:<10} {game.title}: {game.seats} seat(s), bot cap {game.token_cap} code tokens, "
                f"{game.revisions} revisions")
    return EXIT_OK


def _rules(ctx: Any) -> int:
    game = _game(ctx, ctx.args.game)
    if game is None:
        return EXIT_USAGE
    ctx.say(game.rules())
    return EXIT_OK


def _prepare(ctx: Any) -> int:
    game = _game(ctx, ctx.args.game)
    if game is None or not _lane_name(ctx, ctx.args.lane):
        return EXIT_USAGE
    folder = Path(ctx.args.to).expanduser().resolve()
    if folder.is_relative_to(ctx.config.root):
        ctx.complain("the folder must be outside the project, so the tool sees only its own task")
        return EXIT_USAGE
    try:
        prepared = contest.prepare(game, ctx.args.lane, folder, state_dir=ctx.config.state_dir, settings=_settings(ctx))
    except contest.ContestError as exc:
        ctx.complain(str(exc))
        return EXIT_PROBLEMS
    ctx.say(f"Round {prepared.round} of {game.name} for {ctx.args.lane}: {', '.join(prepared.files)} in {folder}")
    ctx.say("Open that folder alone in the tool and ask it to do TASK.md. When bot.py and plan.json are there:")
    ctx.say(f"  trefoil arena submit --game {game.name} --lane {ctx.args.lane} --from {folder}")
    return EXIT_OK


def _say_record(ctx: Any, record: dict) -> int:
    size = record.get("size") or {}
    if record["accepted"]:
        ctx.say(f"Accepted as round {record['round']} of {record['game']} for {record['lane']}: "
                f"{size.get('tokens')} of {record['cap']} code tokens, {size.get('lines')} lines.")
    else:
        ctx.complain(f"The hand-in was rejected and stored as rejected; {record['lane']} keeps its last bot:")
        for problem in record["problems"]:
            ctx.complain(f"  {problem}")
    for note in record.get("plan_notes", []):
        ctx.say(f"  plan: {note}")
    return EXIT_OK if record["accepted"] else EXIT_PROBLEMS


def _submit(ctx: Any) -> int:
    game = _game(ctx, ctx.args.game)
    if game is None or not _lane_name(ctx, ctx.args.lane):
        return EXIT_USAGE
    folder = Path(ctx.args.source).expanduser().resolve()
    marker = contest.prepared_for(folder)
    if marker is None:
        ctx.complain(f"{folder} was not prepared by 'trefoil arena prepare'")
        return EXIT_USAGE
    due = contest.next_round(ctx.config.state_dir, game.name, ctx.args.lane)
    if (marker.get("game"), marker.get("lane"), marker.get("round")) != (game.name, ctx.args.lane, due):
        ctx.complain(
            f"{folder} was prepared for {marker.get('game')}, lane {marker.get('lane')}, round {marker.get('round')}; "
            f"{ctx.args.lane} is due round {due} of {game.name}. Prepare a new folder."
        )
        return EXIT_PROBLEMS
    try:
        record = contest.collect(
            game, ctx.args.lane, folder, state_dir=ctx.config.state_dir, settings=_settings(ctx),
            clock=ctx.services.clock, how="manual", model=ctx.args.model,
        )
    except contest.ContestError as exc:
        ctx.complain(str(exc))
        return EXIT_PROBLEMS
    return _say_record(ctx, record)


def _write(ctx: Any) -> int:
    game = _game(ctx, ctx.args.game)
    if game is None:
        return EXIT_USAGE
    settings = _settings(ctx)
    due = contest.next_round(ctx.config.state_dir, game.name, ctx.args.lane)
    if ctx.config.lane(ctx.args.lane) is not None and due > settings.rounds(game):
        ctx.complain(f"{ctx.args.lane} has used its {settings.rounds(game)} revisions of {game.name}")
        return EXIT_PROBLEMS
    lane, adapter, code = _lane_ready(
        ctx, ctx.args.lane, f"Approve 1 bot-writing call on {ctx.args.lane} ({game.name}, round {due})?")
    if code != EXIT_OK:
        return code
    parent = _scratch_parent(ctx)
    if parent is None:
        return EXIT_PROBLEMS
    ctx.say(f"Asking {lane.name} for round {due} of {game.name} (up to {settings.write_timeout_seconds} s)...")
    try:
        record = contest.write(
            game, lane.name, adapter, model=ctx.args.model or lane.model, state_dir=ctx.config.state_dir,
            settings=settings, clock=ctx.services.clock, scratch_parent=parent,
        )
    except contest.ContestError as exc:
        ctx.complain(str(exc))
        return EXIT_PROBLEMS
    return _say_record(ctx, record)


def _bot(lane: str, record: dict, settings: ArenaSettings) -> BotPlayer:
    return BotPlayer(
        contest.label(lane, record["round"]), Path(record["path"]), lane=lane, round_number=record["round"],
        move_ms=settings.move_ms, load_ms=settings.load_ms, memory_mb=settings.memory_mb,
    )


def _relay(lane: str, records: list[dict], settings: ArenaSettings) -> RelayPlayer:
    """A lane's bots of every round as one player: round N trades month N+1."""
    by_round = {record["round"]: record for record in records}
    newest = records[-1]["round"]
    bots = [_bot(lane, by_round.get(number) or next(by_round[later] for later in sorted(by_round) if later > number),
                 settings) for number in range(newest + 1)]  # a rejected round's month goes to the next kept bot
    return RelayPlayer(contest.label(lane, newest), bots, lane=lane, round_number=newest)


def _bot_entrants(ctx: Any, game: Game, settings: ArenaSettings) -> list[referee.Entrant]:
    entrants = []
    for lane in contest.lanes(ctx.config.state_dir, game.name):
        records = contest.rounds(ctx.config.state_dir, game.name, lane)
        if game.relay and records:
            entrants.append(referee.Entrant(
                contest.label(lane, records[-1]["round"]), BOT,
                lambda lane=lane, records=records: _relay(lane, records, settings), lane=lane,
                round=records[-1]["round"],
            ))
            continue
        for record in records:
            entrants.append(referee.Entrant(
                contest.label(lane, record["round"]), BOT,
                lambda record=record, lane=lane: _bot(lane, record, settings), lane=lane, round=record["round"],
                newest=record is records[-1],
            ))
    return entrants


def _set_up(ctx: Any, game: Game, settings: ArenaSettings, lane: str = "") -> int | None:
    """Give the game its settings and how far the lanes have come. Returns the newest round
    any lane has handed in (0 with none), or None when the game cannot be set up."""
    newest = [records[-1]["round"] for records in (
        contest.rounds(ctx.config.state_dir, game.name, name)
        for name in ([lane] if lane else contest.lanes(ctx.config.state_dir, game.name))) if records]
    try:
        # A game played in months goes only as far as every lane has a bot for.
        game.setup({"state_dir": ctx.config.state_dir, "settings": settings, "rounds": min(newest) if newest else None})
    except ValueError as exc:
        ctx.complain(str(exc))
        return None
    return max(newest, default=0)


def _play(ctx: Any) -> int:
    game = _game(ctx, ctx.args.game)
    if game is None:
        return EXIT_USAGE
    settings = _settings(ctx)
    count = settings.seeds if ctx.args.seeds is None else ctx.args.seeds
    first = settings.seed if ctx.args.seed is None else ctx.args.seed
    matches = settings.live_matches if ctx.args.live_matches is None else ctx.args.live_matches
    if count < 1 or first < 0 or matches < 1:
        ctx.complain("--seeds and --live-matches must be at least 1, and --seed at least 0")
        return EXIT_USAGE
    if ctx.args.live:
        return _play_live(ctx, game, settings, first, matches)
    newest = _set_up(ctx, game, settings)
    if newest is None:
        return EXIT_PROBLEMS
    first += game.fresh_seeds * newest  # a later round is scored on seeds no earlier round's logs showed
    entrants = referee.baseline_entrants(game) + _bot_entrants(ctx, game, settings)
    lanes = sorted({entrant.lane for entrant in entrants if entrant.lane})
    seeds = range(first, first + count)
    total = len(referee.schedule(game.seats, referee.padded(game, list(entrants)), seeds))
    ctx.say(f"{game.name}: {total} matches on seeds {first}..{first + count - 1}; "
            f"bots of {', '.join(lanes) if lanes else 'no lane yet, so only the baselines'}")
    step = max(1, total // 10)
    summary = referee.tournament(
        game, entrants, seeds, state_dir=ctx.config.state_dir, clock=ctx.services.clock,
        analyze_every=settings.analyze_every, log_samples=settings.log_samples,
        progress=lambda done, of: ctx.say(f"[{done}/{of}]") if done % step == 0 or done == of else None,
    )
    ctx.say(f"Recorded {summary.matches} matches as run {summary.run}; kept {summary.logs} match logs for the "
            f"lanes' next round and {len(summary.replays)} replays.")
    if summary.abandoned:
        # A bot that cannot be given its memory limit is not played (D79); that match is not in the ledger.
        ctx.complain(f"the run stopped: {summary.abandoned}. The match it stopped in was not recorded.")
        return EXIT_PROBLEMS
    ctx.say(f"'trefoil arena report --game {game.name}' shows the numbers; 'trefoil arena site' writes the page.")
    return EXIT_OK


def _play_live(ctx: Any, game: Game, settings: ArenaSettings, first: int, matches: int) -> int:
    name = ctx.args.live
    records = contest.rounds(ctx.config.state_dir, game.name, name) if game.relay else []
    if game.relay and not records:
        ctx.complain(f"{name} has no bot for {game.name} yet: its bot plays every day it is not in the banker's seat")
        return EXIT_PROBLEMS
    per = "one call per day in the banker's seat" if game.relay else "one call per decision"
    lane, adapter, code = _lane_ready(
        ctx, name,
        f"Approve up to {matches * settings.live_max_calls} live calls on {name} "
        f"({matches} matches of {game.name}, {per}, at most {settings.live_max_calls} per match)?",
    )
    if code != EXIT_OK:
        return code
    if _set_up(ctx, game, settings, name if game.relay else "") is None:
        return EXIT_PROBLEMS
    parent = _scratch_parent(ctx)
    if parent is None:
        return EXIT_PROBLEMS
    model = ctx.args.model or lane.model

    def make() -> LivePlayer | HybridPlayer:
        live = LivePlayer(
            f"{lane.name}@live", adapter, lane=lane.name, model=model, scratch_parent=parent,
            timeout_s=settings.live_timeout_seconds, max_calls=settings.live_max_calls,
        )
        if not game.relay:
            return live
        return HybridPlayer(f"{lane.name}@live", _relay(lane.name, records, settings), live, role="banker", lane=lane.name)

    entrants = [referee.Entrant(f"{lane.name}@live", LIVE, make, lane=lane.name)] + referee.baseline_entrants(game)
    tables = referee.live_tables(game, entrants, range(first, first + matches))
    summary = referee.tournament(
        game, entrants, (), state_dir=ctx.config.state_dir, clock=ctx.services.clock, mode="live", analyze_every=1,
        log_samples=0, tables=tables, progress=lambda done, of: ctx.say(f"[{done}/{of}] live match recorded"),
    )
    ctx.say(f"Recorded {summary.matches} of {matches} live matches as run {summary.run}.")
    if summary.abandoned:
        # A call that could not be made says nothing about the model, so that match is not in the ledger.
        ctx.complain(f"a live match stopped ({summary.abandoned}); it was not recorded")
        return EXIT_PROBLEMS
    return EXIT_OK


def _report(ctx: Any) -> int:
    if ctx.args.game and _game(ctx, ctx.args.game) is None:
        return EXIT_USAGE
    document = metrics.report(ctx.config.state_dir, _settings(ctx), ctx.args.game or "")
    if ctx.args.json:
        ctx.say(json.dumps(document, ensure_ascii=False, indent=2))
    else:
        for line in metrics.render_text(document):
            ctx.say(line)
    return EXIT_OK


def _site(ctx: Any) -> int:
    path = Path(ctx.args.out).expanduser() if ctx.args.out else store.page_path(ctx.config.state_dir)
    document = metrics.report(ctx.config.state_dir, _settings(ctx))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(site.render(document, ctx.config.state_dir, path.parent), encoding="utf-8")
    except OSError as exc:
        ctx.complain(f"cannot write {path}: {exc}")
        return EXIT_PROBLEMS
    ctx.say(f"Wrote {path} ({len(document['games'])} game(s)). It is one file with no scripts; open it in a browser.")
    return EXIT_OK


def _market_build(ctx: Any) -> int:
    folder = Path(ctx.args.source).expanduser().resolve()
    if not store.NAME.fullmatch(ctx.args.edition):
        ctx.complain("--edition must be letters, digits, '-' and '_', such as 2026-12")
        return EXIT_USAGE
    try:
        pool = market_build.build(folder, ctx.args.edition)
    except market_build.BuildError as exc:
        ctx.complain(str(exc))
        return EXIT_PROBLEMS
    path = store.market_pool_path(ctx.config.state_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(market_data.pool_document(pool), separators=(",", ":")), encoding="utf-8")
    except OSError as exc:
        ctx.complain(f"cannot write {path}: {exc}")
        return EXIT_PROBLEMS
    ctx.say(f"Built the {pool.edition} pool: {len(pool.sources)} companies over {pool.days} trading days, kept at {path}.")
    ctx.say("It stays on this computer. Flow and crowd are estimates from price and volume, not reported figures.")
    return EXIT_OK


def _market_show(ctx: Any) -> int:
    game = _game(ctx, ctx.args.game)
    if game is None or not hasattr(game, "market"):
        ctx.complain("--game must be one of the paper-trading games")
        return EXIT_USAGE
    if _set_up(ctx, game, _settings(ctx)) is None:
        return EXIT_PROBLEMS
    try:
        market = game.market(ctx.args.seed)
    except ValueError as exc:
        ctx.complain(str(exc))
        return EXIT_PROBLEMS
    plan = market.plan
    ctx.say(f"{game.name} seed {plan.seed}, edition {plan.edition}: a {plan.kind} market of {plan.days} trading days, "
            f"joins every {plan.tempo}; {'generated practice data' if market.synthetic else 'built from supplied files'}.")
    for stock in market.stocks:
        rows = ", ".join(f"{ticker} from day {first - market_data.WARMUP}" for first, ticker in stock.segments)
        left = f"; leaves the market ({stock.end})" if stock.last is not None else ""
        ctx.say(f"  {stock.ticker:<6} {stock.name}: {'spliced' if stock.spliced else 'its own rows'} ({rows}){left}")
    ctx.say(f"  {sum(len(items) for items in market.news.values())} news items, all written by the game.")
    return EXIT_OK


def _say_viewer(ctx: Any, record: dict) -> int:
    if record["accepted"]:
        ctx.say(f"Kept the viewer of {record['lane']}: {record['bytes']:,} of {record['cap']:,} bytes, read but not run.")
        ctx.say("'trefoil arena render page' puts every kept viewer into one page to open in a browser.")
        return EXIT_OK
    ctx.complain(f"The viewer was rejected and kept as rejected; an earlier viewer of {record['lane']} stays:")
    for problem in record["problems"]:
        ctx.complain(f"  {problem}")
    return EXIT_PROBLEMS


def _render_prepare(ctx: Any) -> int:
    if not _lane_name(ctx, ctx.args.lane):
        return EXIT_USAGE
    folder = Path(ctx.args.to).expanduser().resolve()
    if folder.is_relative_to(ctx.config.root):
        ctx.complain("the folder must be outside the project, so the tool sees only its own task")
        return EXIT_USAGE
    try:
        prepared = render_contest.prepare(
            ctx.args.lane, folder, state_dir=ctx.config.state_dir, seed=_settings(ctx).seed)
    except contest.ContestError as exc:
        ctx.complain(str(exc))
        return EXIT_PROBLEMS
    ctx.say(f"Viewer task for {ctx.args.lane}: {', '.join(prepared.files)} in {folder}")
    ctx.say("This is the optional test and spends that tool's quota. Open the folder alone in the tool and ask it")
    ctx.say("to do TASK.md. When viewer.html is there:")
    ctx.say(f"  trefoil arena render submit --lane {ctx.args.lane} --from {folder}")
    return EXIT_OK


def _render_submit(ctx: Any) -> int:
    if not _lane_name(ctx, ctx.args.lane):
        return EXIT_USAGE
    folder = Path(ctx.args.source).expanduser().resolve()
    marker = render_contest.prepared_for(folder)
    if marker is None or marker.get("lane") != ctx.args.lane:
        ctx.complain(f"{folder} was not prepared by 'trefoil arena render prepare' for {ctx.args.lane}")
        return EXIT_USAGE
    try:
        record = render_contest.collect(
            ctx.args.lane, folder, state_dir=ctx.config.state_dir, clock=ctx.services.clock, how="manual",
            model=ctx.args.model,
        )
    except contest.ContestError as exc:
        ctx.complain(str(exc))
        return EXIT_PROBLEMS
    return _say_viewer(ctx, record)


def _render_write(ctx: Any) -> int:
    settings = _settings(ctx)
    if not settings.render_test:
        ctx.complain("the rendering test is off; set render_test = true under [arena] to let Trefoil spend calls on it")
        return EXIT_PROBLEMS
    lane, adapter, code = _lane_ready(
        ctx, ctx.args.lane,
        f"Approve 1 viewer-writing call on {ctx.args.lane}? It is the optional rendering test, runs up to "
        f"{settings.write_timeout_seconds} s and says nothing about how the lane plays.",
    )
    if code != EXIT_OK:
        return code
    parent = _scratch_parent(ctx)
    if parent is None:
        return EXIT_PROBLEMS
    ctx.say(f"Asking {lane.name} for its viewer (up to {settings.write_timeout_seconds} s)...")
    try:
        record = render_contest.write(
            lane.name, adapter, model=ctx.args.model or lane.model, state_dir=ctx.config.state_dir, seed=settings.seed,
            timeout_s=settings.write_timeout_seconds, clock=ctx.services.clock, scratch_parent=parent,
        )
    except contest.ContestError as exc:
        ctx.complain(str(exc))
        return EXIT_PROBLEMS
    return _say_viewer(ctx, record)


def _render_page(ctx: Any) -> int:
    path = (Path(ctx.args.out).expanduser() if ctx.args.out
            else render_contest.render_dir(ctx.config.state_dir) / render_contest.PAGE_FILE)
    page = render_contest.page(ctx.config.state_dir)
    if page is None:
        ctx.complain("no viewer has been kept yet; see 'trefoil arena render prepare' and 'render write'")
        return EXIT_PROBLEMS
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(page, encoding="utf-8")
    except OSError as exc:
        ctx.complain(f"cannot write {path}: {exc}")
        return EXIT_PROBLEMS
    lanes = ", ".join(render_contest.entries(ctx.config.state_dir))
    ctx.say(f"Wrote {path} with the viewers of {lanes}. Open it in a browser from disk: each viewer runs in a")
    ctx.say("sandboxed frame with the network blocked. Looks are for your eyes; the page only measures.")
    return EXIT_OK
