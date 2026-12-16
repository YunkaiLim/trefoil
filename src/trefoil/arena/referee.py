"""One referee for every game: it owns the state, shows each seat only its own view, checks
every answer and counts what went wrong. ``tournament`` plays a fixed schedule and writes one
ledger row per match."""

from __future__ import annotations

import itertools
import json
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from trefoil import ledger
from trefoil.arena import store
from trefoil.arena.game import Game, same_action
from trefoil.arena.players import BASELINE, BOT, LIVE, Answer, FunctionPlayer, Player, PlayerFailure

EVENTS_SHOWN = 30  # newest events a view carries
HISTORY_SHOWN = 6  # of a seat's own last decisions
ANALYZE_LEGAL = 40  # the one-step analysis is skipped when a decision has more options
BLUNDER = 0.15  # a choice that gives away this much of the 0..1 estimate
BEST = 1e-9
DETAIL_CHARS = 6000
DETAIL_ITEMS = 24


def _resolve(value: Any, legal: Sequence[Any], game: Game | None = None, state: Any = None) -> tuple[Any, str]:
    """``(the legal action meant, its reason)``; ``(None, "")`` when the value names none. An
    answer that is not listed is put to the game, for games whose actions carry free numbers."""
    if isinstance(value, bool):
        return None, ""
    if isinstance(value, int):
        return (legal[value], "") if 0 <= value < len(legal) else (None, "")
    if isinstance(value, dict):
        why = value.get("why")
        reason = ledger.text(why, 200) if isinstance(why, str) else ""
        bare = {key: item for key, item in value.items() if key != "why"}
        for action in legal:
            if same_action(bare, action):
                return action, reason
        if game is not None:
            try:
                action = game.accept(state, bare)
            except Exception:  # a game's check that fails on a strange answer calls it not legal
                action = None
            if action is not None:
                return action, reason
    return None, ""


def _tally(game: Game) -> dict[str, Any]:
    return {
        "decisions": 0, "asked": 0, "own": 0, "illegal": 0, "timeouts": 0, "crashes": 0, "errors": 0, "capped": 0,
        "fallbacks": 0, "ms": 0.0, "ms_max": 0.0, "tokens": 0, "token_calls": 0,
        "probes": {probe.name: [0, 0] for probe in game.probes()},
        "claims": [0, 0], "considered": [0, 0], "analyzed": 0, "regret": 0.0, "best": 0, "blunders": 0,
    }


def _regret(game: Game, state: Any, seat: int, legal: Sequence[Any], chosen: Any) -> float | None:
    """How much of the game's own estimate the chosen action gives away against the best
    single step. None when it cannot be worked out."""
    try:
        values = []
        mine = None
        for action in legal:
            copy = game.clone(state)
            game.apply(copy, action)
            value = float(game.evaluate(copy, seat))
            values.append(value)
            if mine is None and action is chosen:
                mine = value
        return None if mine is None else max(0.0, max(values) - mine)
    except Exception:  # an analysis that fails must not decide a match
        return None


def play(game: Game, players: Sequence[Player], seed: int, *, record: bool = False, analyze: bool = False) -> dict:
    """Play one match. Raises ``PlayerFailure`` when a live call could not be made or a bot
    cannot be given its memory limit. A game with a shadow has the same players play it too
    (never a live one: that would double the calls), and what the game makes of the two runs
    joins the match's detail."""
    outcome, state = _match(game, players, seed, record=record, analyze=analyze)
    shadow = game.shadow()
    if shadow is not None and all(player.kind != LIVE for player in players):
        other, other_state = _match(shadow, players, seed, record=False, analyze=False)
        outcome["detail"] = {**outcome["detail"], **game.compare(state, other_state, outcome, other)}
    return outcome


def _match(game: Game, players: Sequence[Player], seed: int, *, record: bool, analyze: bool) -> tuple[dict, Any]:
    if len(players) != game.seats:
        raise ValueError(f"{game.name} seats {game.seats}, not {len(players)}")
    probes = game.probes()
    tallies = [_tally(game) for _ in players]
    waiting: list[list[dict]] = [[] for _ in players]  # events a seat has not been shown yet
    history: list[list[dict]] = [[] for _ in players]
    queued: list[list[Any]] = [[] for _ in players]
    events_log: list[dict] = []
    decisions_log: list[list[dict]] = [[] for _ in players]
    frames: list[dict] = []
    state = game.new(seed)
    started: list[Player] = []
    count = 0
    try:
        for seat, player in enumerate(players):
            started.append(player)
            player.begin(game, seed, seat)
        if record:
            frame = game.snapshot(state)
            if frame is not None:
                frames.append(frame)
        while count < game.max_decisions:
            seat = game.to_move(state)
            if seat is None:
                break
            tally = tallies[seat]
            legal = game.legal(state)
            view = dict(game.view(state, seat))
            shown = waiting[seat][-EVENTS_SHOWN:]
            waiting[seat] = []
            view["events"] = shown
            view["history"] = history[seat][-HISTORY_SHOWN:]
            action, note, problem, answer = None, "", "", None
            while queued[seat] and action is None:  # the rest of a several-action answer
                action, note = _resolve(queued[seat].pop(0), legal, game, state)
                if action is None:
                    queued[seat] = []  # the position changed under the plan: ask again
            if action is None:
                answer = players[seat].decide(view)
                if answer.asked:
                    tally["asked"] += 1
                    tally["ms"] += answer.ms
                    tally["ms_max"] = max(tally["ms_max"], answer.ms)
                if answer.tokens is not None:
                    tally["tokens"] += answer.tokens
                    tally["token_calls"] += 1
                if answer.problem:
                    problem = answer.problem
                    key = {"timeout": "timeouts", "crash": "crashes", "memory": "crashes", "call cap": "capped",
                           "dead": ""}.get(problem, "errors")
                    if key:
                        tally[key] += 1
                else:
                    action, why = _resolve(answer.actions[0] if answer.actions else None, legal, game, state)
                    note = answer.note or why
                    if action is None:
                        problem = "illegal"
                        tally["illegal"] += 1
                    else:
                        queued[seat] = list(answer.actions[1:])
            own = action is not None
            if own:
                tally["own"] += 1
                for probe in probes:
                    try:
                        verdict = probe.test(view, action)
                    except Exception:
                        verdict = None
                    if verdict is not None:
                        tally["probes"][probe.name][0] += bool(verdict)
                        tally["probes"][probe.name][1] += 1
                    if answer is not None and probe.name in answer.claims and verdict is not None:
                        tally["claims"][0] += bool(verdict)
                        tally["claims"][1] += 1
                if answer is not None and players[seat].kind == LIVE:
                    others = {
                        json.dumps(found, sort_keys=True, default=str)
                        for found in (_resolve(item, legal)[0] for item in answer.considered)
                        if found is not None and found is not action
                    }
                    tally["considered"][0] += len(others)
                    tally["considered"][1] += 1
                if analyze and 2 <= len(legal) <= ANALYZE_LEGAL:
                    regret = _regret(game, state, seat, legal, action)
                    if regret is not None:
                        tally["analyzed"] += 1
                        tally["regret"] += regret
                        tally["best"] += regret <= BEST
                        tally["blunders"] += regret >= BLUNDER
            else:
                action = game.fallback(state)
                note = ""
                tally["fallbacks"] += 1
            tally["decisions"] += 1
            entry = {"n": count, "action": action}
            if note:
                entry["note"] = note
            if problem:
                entry["problem"] = problem
            history[seat].append(entry)
            if record:
                logged = dict(entry)
                logged["view"] = {key: value for key, value in view.items() if key != "legal"}
                logged["options"] = len(legal)
                decisions_log[seat].append(logged)
            for event in game.apply(state, action, note):
                if record:
                    events_log.append({"n": count, **event})
                private = event.get("private")
                public = {key: value for key, value in event.items() if key != "private"}
                for other in range(len(players)):
                    if private is None or private == other:
                        waiting[other].append(public)
            count += 1
            if record:
                frame = game.snapshot(state)
                if frame is not None:
                    frames.append(frame)
        result = game.result(state)
        stopped = result is None
        if stopped:
            result = game.adjudicate(state)
    finally:
        for player in started:
            try:
                player.end()
            except Exception:  # closing one player must not keep the others open
                pass
    outcome = {
        "game": game.name, "seed": seed, "decisions": count, "stopped": stopped,
        "scores": [float(score) for score in result["scores"]], "ranking": list(result["ranking"]),
        "reason": str(result.get("reason", "")), "detail": result.get("detail") or {}, "analyzed": analyze,
        "seats": tallies,
    }
    if record:
        outcome["record"] = {"events": events_log, "decisions": decisions_log, "frames": frames}
    return outcome, state


# --- the schedule ---------------------------------------------------------------------


@dataclass
class Entrant:
    """One contestant of a run. ``make`` builds a fresh player for one match."""

    label: str
    kind: str  # players.BASELINE, BOT or LIVE
    make: Callable[[], Player]
    lane: str = ""
    round: int | None = None
    newest: bool = True  # False for a lane's older bots, which meet only the baselines


def baseline_entrants(game: Game) -> list[Entrant]:
    return [
        Entrant(name, BASELINE, lambda name=name, bot=bot: FunctionPlayer(name, bot))
        for name, bot in sorted(game.baselines().items(), key=lambda item: (item[0] != "random", item[0]))
    ]


def padded(game: Game, entrants: list[Entrant]) -> list[Entrant]:
    """With fewer contestants than seats, more copies of the strongest baseline fill the table."""
    baselines = game.baselines()
    name = "greedy" if "greedy" in baselines else sorted(baselines)[-1]
    copy = 2
    while len(entrants) < game.seats:
        label = f"{name}#{copy}"
        entrants.append(Entrant(label, BASELINE, lambda label=label: FunctionPlayer(label, baselines[name])))
        copy += 1
    return entrants


def _orders(group: Sequence[int]) -> list[tuple[int, ...]]:
    """Every rotation of a table, so each contestant sits in each seat once."""
    return [tuple(group[index:]) + tuple(group[:index]) for index in range(len(group))]


def schedule(seats: int, entrants: Sequence[Entrant], seeds: Sequence[int]) -> list[tuple[int, tuple[int, ...]]]:
    """``(seed, entrant indices by seat)`` for one run. Every table of current contestants
    plays every seed once per rotation; a lane's older bots meet only the baselines."""
    current = [index for index, entrant in enumerate(entrants) if entrant.newest or entrant.kind != BOT]
    older = [index for index in range(len(entrants)) if index not in current]
    yardstick = [index for index in current if entrants[index].kind == BASELINE]
    tables = list(itertools.combinations(current, seats))
    for index in older:
        if seats == 1:
            tables.append((index,))
        elif seats == 2:
            tables.extend((index, other) for other in yardstick)
        else:
            tables.extend((index, *others) for others in itertools.combinations(yardstick, seats - 1))
    return [(seed, order) for table in tables for seed in seeds for order in _orders(table)]


# --- what a match leaves behind ---------------------------------------------------------


def _trim(value: Any, depth: int = 0) -> Any:
    if isinstance(value, dict):
        return {str(key): _trim(item, depth + 1) for key, item in list(value.items())[:DETAIL_ITEMS * 2]}
    if isinstance(value, (list, tuple)):
        return [_trim(item, depth + 1) for item in list(value)[:DETAIL_ITEMS]]
    if isinstance(value, str):
        return ledger.text(value, 200)
    return value


def trimmed_detail(detail: Any) -> Any:
    """A match's game-specific detail, cut to a size a ledger row can carry."""
    cut = _trim(detail)
    if len(json.dumps(cut, ensure_ascii=False, default=str)) <= DETAIL_CHARS:
        return cut
    if isinstance(cut, dict):  # drop the largest parts first, and say so
        sizes = sorted(cut, key=lambda key: -len(json.dumps(cut[key], ensure_ascii=False, default=str)))
        for key in sizes:
            cut[key] = "(cut)"
            if len(json.dumps(cut, ensure_ascii=False, default=str)) <= DETAIL_CHARS:
                return cut
    return {"cut": True}


def seat_row(entrant: Entrant, score: float, rank: int, tally: dict) -> dict:
    """One seat of a ledger row: who sat there and its tallies, zeros and blanks left out."""
    row: dict[str, Any] = {"label": entrant.label, "kind": entrant.kind, "score": round(score, 4), "rank": rank}
    if entrant.lane:
        row["lane"] = entrant.lane
    if entrant.round is not None:
        row["round"] = entrant.round
    for key in ("decisions", "asked", "own", "illegal", "timeouts", "crashes", "errors", "capped", "fallbacks",
                "analyzed", "best", "blunders"):
        if tally[key]:
            row[key] = int(tally[key])
    if tally["asked"]:
        row["ms"] = round(tally["ms"], 2)
        row["ms_max"] = round(tally["ms_max"], 2)
    if tally["token_calls"]:
        row["tokens"] = tally["tokens"]
    if tally["analyzed"]:
        row["regret"] = round(tally["regret"], 4)
    probes = {name: pair for name, pair in tally["probes"].items() if pair[1]}
    if probes:
        row["probes"] = probes
    for key in ("claims", "considered"):
        if tally[key][1]:
            row[key] = tally[key]
    return row


def match_row(now: datetime, run: str, mode: str, table: Sequence[Entrant], outcome: dict) -> dict:
    ranks = {seat: place + 1 for place, seat in enumerate(outcome["ranking"])}
    row = {
        "time": now.isoformat(), "run": run, "game": outcome["game"], "mode": mode, "seed": outcome["seed"],
        "decisions": outcome["decisions"], "reason": ledger.text(outcome["reason"], 200),
        "seats": [
            seat_row(entrant, outcome["scores"][seat], ranks.get(seat, len(table)), outcome["seats"][seat])
            for seat, entrant in enumerate(table)
        ],
        "detail": trimmed_detail(outcome["detail"]),
    }
    if outcome["stopped"]:
        row["stopped"] = True
    if outcome["analyzed"]:
        row["analyzed"] = True
    return row


def _named(table: Sequence[Entrant], seat: int) -> list[str]:
    """The table as one seat may know it: baselines by name, every other lane as "rival"."""
    return [
        "you" if index == seat else entrant.label if entrant.kind == BASELINE else "rival"
        for index, entrant in enumerate(table)
    ]


_SHOWN_TALLIES = ("decisions", "illegal", "timeouts", "crashes", "errors", "fallbacks")


def own_log(table: Sequence[Entrant], seat: int, outcome: dict, views: int = 12) -> dict:
    """A match as one seat saw it: its decisions, what it was shown, and how it ended. The
    full view is kept for the decisions with a problem and an even sample of the rest."""
    decisions = outcome["record"]["decisions"][seat]
    step = max(1, len(decisions) // views)
    kept = []
    for index, decision in enumerate(decisions):
        entry = {key: value for key, value in decision.items() if key != "view"}
        entry["events"] = decision["view"].get("events", [])
        if index % step == 0 or index == len(decisions) - 1 or "problem" in decision:
            entry["view"] = {key: value for key, value in decision["view"].items() if key not in ("events", "history")}
        kept.append(entry)
    return {
        "game": outcome["game"], "seed": outcome["seed"], "your_seat": seat, "table": _named(table, seat),
        "your_score": outcome["scores"][seat], "scores": outcome["scores"], "ranking": outcome["ranking"],
        "reason": outcome["reason"], "stopped": outcome["stopped"],
        "your_problems": {key: outcome["seats"][seat][key] for key in _SHOWN_TALLIES},
        "decisions": kept,
    }


def replay(table: Sequence[Entrant], outcome: dict) -> dict:
    """A whole recorded match, for the page and for any viewer of ``frames``."""
    return {
        "game": outcome["game"], "seed": outcome["seed"], "labels": [entrant.label for entrant in table],
        "result": {key: outcome[key] for key in ("scores", "ranking", "reason", "stopped", "decisions")},
        "detail": trimmed_detail(outcome["detail"]),
        "events": outcome["record"]["events"], "frames": outcome["record"]["frames"],
    }


def _write_json(path: Path, document: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, ensure_ascii=False, separators=(",", ":"), default=str), encoding="utf-8")


def new_run_id(now: datetime, game: str) -> str:
    return f"{now.strftime('%Y%m%dT%H%M%S')}-{game}-{secrets.token_hex(3)}"


@dataclass
class RunSummary:
    run: str
    game: str
    mode: str
    matches: int = 0
    abandoned: str = ""  # why the run stopped early (a PlayerFailure)
    logs: int = 0
    replays: tuple[str, ...] = ()


def tournament(
    game: Game,
    entrants: Sequence[Entrant],
    seeds: Sequence[int],
    *,
    state_dir: Path,
    clock: Callable[[], datetime],
    mode: str = "bots",
    analyze_every: int = 4,
    log_samples: int = 6,
    replays: int = 2,
    tables: Sequence[tuple[int, tuple[int, ...]]] | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> RunSummary:
    """Play a schedule (the full one unless ``tables`` is given) and record every match.
    A match a player failed in (a live call, a bot without its memory limit) is not recorded,
    and ends the run there."""
    entrants = padded(game, list(entrants))
    plan = list(tables) if tables is not None else schedule(game.seats, entrants, seeds)
    summary = RunSummary(new_run_id(clock(), game.name), game.name, mode)
    path = store.matches_path(state_dir)
    seed_order = {seed: index for index, seed in enumerate(dict.fromkeys(seed for seed, _ in plan))}
    samples: dict[int, list[tuple[float, int, dict]]] = {}  # entrant index -> (score, order, own log)
    shows: list[tuple[int, int, dict]] = []  # (non-baseline seats, order, replay)
    for number, (seed, order) in enumerate(plan):
        table = [entrants[index] for index in order]
        watched = [seat for seat, entrant in enumerate(table) if entrant.kind != BASELINE and entrant.newest]
        analyze = bool(analyze_every) and seed_order[seed] % analyze_every == 0
        try:
            outcome = play(game, [entrant.make() for entrant in table], seed, record=bool(watched), analyze=analyze)
        except PlayerFailure as failure:
            summary.abandoned = str(failure) or "a live call failed"
            break
        ledger.append(path, match_row(clock(), summary.run, mode, table, outcome))
        summary.matches += 1
        for seat in watched:
            if log_samples:
                kept = samples.setdefault(order[seat], [])
                kept.append((outcome["scores"][seat], number, own_log(table, seat, outcome)))
                samples[order[seat]] = _spread(kept, log_samples)
        if watched and replays:
            shows.append((len(watched), number, replay(table, outcome)))
            shows = sorted(shows, key=lambda item: (-item[0], item[1]))[:replays]
        if progress is not None:
            progress(number + 1, len(plan))
    for index, kept in samples.items():
        entrant = entrants[index]
        if entrant.kind != BOT or entrant.round is None:
            continue
        folder = store.logs_dir(state_dir, game.name, entrant.lane, entrant.round)
        if folder.is_dir():
            for old in folder.glob("match-*.json"):
                old.unlink()
        for score, number, log in sorted(kept):
            _write_json(folder / f"match-{number:04d}-seed{log['seed']}-seat{log['your_seat']}.json", log)
            summary.logs += 1
    names = []
    for _, number, document in shows:
        name = f"{summary.run}-m{number:04d}.json"
        _write_json(store.replays_dir(state_dir, game.name) / name, document)
        names.append(name)
        viewer = _viewer_page(document)
        if viewer:
            (store.replays_dir(state_dir, game.name) / name).with_suffix(".html").write_text(viewer, encoding="utf-8")
    summary.replays = tuple(names)
    return summary


def _viewer_page(document: dict) -> str:
    """A 3D page for a replay whose frames the viewer understands; "" for every other match."""
    if not document["frames"]:
        return ""
    try:
        from trefoil.arena import replay3d  # only games with snapshots ever need it

        events = [{**event, "at": event.get("n", 0) + 1} for event in document["events"]]  # frame 0 is the start
        return replay3d.page(replay3d.record(
            document["game"], document["seed"], document["labels"], document["frames"], events, document["result"]))
    except Exception:  # a viewer that cannot draw a match must not fail the run that played it
        return ""


def _spread(items: list[tuple[float, int, dict]], limit: int) -> list[tuple[float, int, dict]]:
    """Keep the worst half and the best half of a lane's matches, by its own score."""
    if len(items) <= limit:
        return items
    ordered = sorted(items, key=lambda item: (item[0], item[1]))
    low = (limit + 1) // 2
    return ordered[:low] + ordered[len(ordered) - (limit - low):]


def live_tables(game: Game, entrants: Sequence[Entrant], seeds: Sequence[int]) -> list[tuple[int, tuple[int, ...]]]:
    """The few live matches: the live entrant (index 0) against the baselines, one match per
    seed, moving one seat on each time."""
    entrants = padded(game, list(entrants))
    others = [index for index, entrant in enumerate(entrants) if index and entrant.kind == BASELINE]
    others = sorted(others, key=lambda index: entrants[index].label != "greedy")[: game.seats - 1]
    table = (0, *sorted(others))
    return [(seed, _orders(table)[number % game.seats]) for number, seed in enumerate(seeds)]


__all__ = ["Answer", "Entrant", "RunSummary", "play", "schedule", "tournament", "live_tables", "baseline_entrants"]
