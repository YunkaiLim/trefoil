"""The bot-writing contest: each lane reads the rules, hands in one bot under a size cap, then
may revise it a few times after seeing its own matches. A lane never sees another lane's code.

Two routes lead here. ``write`` asks the lane's official CLI in a scratch folder outside the
project. ``prepare`` and ``collect`` are the same two halves for a tool with no headless CLI:
the owner gives the folder to the tool by hand and then submits it."""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from trefoil import ledger
from trefoil.adapters.base import AgentAdapter, RunRequest
from trefoil.arena import store
from trefoil.arena.game import Game
from trefoil.arena.limits import MAX_BYTES
from trefoil.arena.sandbox import ALLOWED_IMPORTS, check_source
from trefoil.arena.store import ArenaSettings
from trefoil.canary.tasks import _last_json_object
from trefoil.gitutil import git

BOT_FILE = "bot.py"
PLAN_FILE = "plan.json"
MARKER_FILE = "arena.json"  # which game, lane and round a prepared folder is for
_PYTHON_BLOCK = re.compile(r"```(?:python|py)[^\n]*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_ROUND_FILE = re.compile(r"r(\d+)\.json")


class ContestError(Exception):
    """The step could not be done; nothing was recorded."""


@dataclass(frozen=True)
class Prepared:
    folder: Path
    round: int
    files: tuple[str, ...]
    prompt: str


def label(lane: str, round_number: int) -> str:
    return f"{lane}@r{round_number}"


# --- the store of handed-in bots --------------------------------------------------------


def _load(path: Path) -> dict | None:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def lanes(state_dir: Path, game: str) -> list[str]:
    base = store.bots_dir(state_dir, game)
    return sorted(path.name for path in base.iterdir() if path.is_dir()) if base.is_dir() else []


def rounds(state_dir: Path, game: str, lane: str) -> list[dict]:
    """The lane's accepted hand-ins, oldest first; each record gains ``path`` (its bot file)."""
    folder = store.bots_dir(state_dir, game, lane)
    found = []
    for path in folder.glob("r*.json") if folder.is_dir() else ():
        match = _ROUND_FILE.fullmatch(path.name)
        record = _load(path) if match else None
        bot = path.with_suffix(".py")
        if record is not None and bot.is_file():
            found.append({**record, "round": int(match.group(1)), "path": str(bot)})
    return sorted(found, key=lambda record: record["round"])


def rejected(state_dir: Path, game: str, lane: str) -> list[dict]:
    folder = store.bots_dir(state_dir, game, lane)
    paths = sorted(folder.glob("rejected-*.json")) if folder.is_dir() else []
    return [record for record in map(_load, paths) if record is not None]


def next_round(state_dir: Path, game: str, lane: str) -> int:
    done = rounds(state_dir, game, lane)
    return done[-1]["round"] + 1 if done else 0


# --- what a lane is given ----------------------------------------------------------------

TASK = """\
# Task: write a bot for {title}

You write one small program that plays {title} for you. After you hand it in it plays many
matches by itself against other bots and two baseline bots; nobody asks you anything during
play. The complete rules are in RULES.md. This is round {round} of {last} (round 0 is the
first hand-in; after each round you see your own matches and may hand in a new bot).

## What to hand in

Write two files into this folder:

1. `bot.py`: one Python 3 file that defines `choose(view)`.
2. `plan.json`: one JSON object:

       {{"plan": "<one paragraph: how your bot plays and why>",
        "claims": {{"<habit name>": true or false, ...}},
        "forecast": {{"random": <0..1>, "greedy": <0..1>}}}}

If you cannot write files, print the whole bot in one ```python block, and after it the plan
as one JSON object.

## The interface

- `choose(view)` is called once for each of your decisions. `view` is the JSON object RULES.md
  describes, plus `view["events"]` (what happened since your last decision, oldest first) and
  `view["history"]` (your own last few decisions).
- Return one element of `view["legal"]`, or its index in that list. You may return a copy of
  the action with a `"why"` string added: one line saying why. Some games judge that reason.
- Any other return value is not legal: the game's safe default (the last entry of
  `view["legal"]`) is played for you and the mistake is counted.
- The file is loaded once per match and keeps its globals for that match. `random` is seeded
  with the match seed, so a match replays exactly.

## Limits

- Size: at most {cap} code tokens (Python tokens; comments, blank lines and indentation are
  free, a long string or number costs extra). A larger bot is rejected.
- Imports: only {imports}.
- No files, no network, no `eval`, `exec`, `open`, `getattr`, and no names that start with two
  underscores (defining methods such as `__init__` is fine).
- Clock: {move_ms} ms for each decision and {load_ms} ms to load. Memory: {memory_mb} MB.
  A bot that runs over its clock, goes over its memory or crashes is stopped for the rest of
  that match and the safe default is played for it every time.

## Your plan

`plan` is checked against what your bot really does, so describe the bot you hand in.
{habits}
`forecast` is the share of matches (0 to 1) in which your bot will finish ahead of each
baseline; a tie counts half. "random" picks any legal action; "greedy" follows a simple rule
of thumb.{solo}
{revision}"""

_HABITS = """\
In `claims`, say for each habit below whether your bot does it whenever it has the chance
(true) or does not (false). Leave out a habit you are unsure about.

{lines}
"""

_REVISION = """
## What you have from the last round

- `previous_bot.py` and `previous_plan.json`: what you handed in.
- `my_results.json`: your scores by table. Baselines are named; every other bot is "rival".
- `my_matches/`: a few of your own matches as your bot saw them, your worst and your best:
  each decision with what it was shown, what it played and any problem.

You never see another bot's code. Hand in a whole new `bot.py` and `plan.json`.
"""

PROMPT = """\
Do the task described in TASK.md in this folder. Work only inside this folder and do not use
the network. TASK.md and RULES.md follow, so you need not open them.

{task}

---

{rules}
"""


def task_text(game: Game, settings: ArenaSettings, round_number: int) -> str:
    probes = game.probes()
    habits = _HABITS.format(lines="\n".join(f"- `{probe.name}`: {probe.text}" for probe in probes)) if probes else ""
    solo = (
        " This game is played alone: you are ahead of a baseline on a seed when your score there is higher."
        if game.seats == 1 else ""
    )
    return TASK.format(
        title=game.title or game.name, round=round_number, last=settings.rounds(game), cap=settings.cap(game),
        imports=", ".join(ALLOWED_IMPORTS), move_ms=settings.move_ms, load_ms=settings.load_ms,
        memory_mb=settings.memory_mb, habits=habits, solo=solo, revision=_REVISION if round_number else "",
    )


def own_results(state_dir: Path, game: str, lane: str, round_number: int) -> dict:
    """The lane's last round as numbers: the newest run its bot played, by table."""
    rows, _ = ledger.read(store.matches_path(state_dir), store.LEDGER_LIMIT)
    mine = label(lane, round_number)
    played = [row for row in rows if row.get("game") == game and row.get("mode") == "bots"
              and any(seat.get("label") == mine for seat in row.get("seats", []))]
    if not played:
        return {"matches": 0, "note": "this bot has not played yet"}
    run = played[-1].get("run")
    tables: dict[tuple[str, ...], list[tuple[float, int]]] = {}
    totals = dict.fromkeys(("decisions", "illegal", "timeouts", "crashes", "errors", "fallbacks"), 0)
    scores = []
    for row in played:
        if row.get("run") != run:
            continue
        for seat in row["seats"]:
            if seat.get("label") != mine:
                continue
            others = tuple(sorted(
                other["label"] if other.get("kind") == "baseline" else "rival"
                for other in row["seats"] if other is not seat
            ))
            tables.setdefault(others, []).append((seat.get("score", 0.0), seat.get("rank", 0)))
            scores.append(seat.get("score", 0.0))
            for key in totals:
                totals[key] += seat.get(key, 0)
    return {
        "matches": len(scores), "mean_score": round(sum(scores) / len(scores), 4),
        "by_table": [
            {"opponents": list(others), "matches": len(results),
             "mean_score": round(sum(score for score, _ in results) / len(results), 4),
             "first_places": sum(rank == 1 for _, rank in results)}
            for others, results in sorted(tables.items())
        ],
        "problems": totals,
    }


def prepare(game: Game, lane: str, folder: Path, *, state_dir: Path, settings: ArenaSettings) -> Prepared:
    """Fill ``folder`` with everything the lane may know for its next round, and nothing else."""
    if not store.NAME.fullmatch(lane):
        raise ContestError(f"'{lane}' is not a usable lane name (letters, digits, '-' and '_')")
    round_number = next_round(state_dir, game.name, lane)
    if round_number > settings.rounds(game):
        raise ContestError(f"{lane} has used its {settings.rounds(game)} revisions of {game.name}")
    folder = Path(folder)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        if any(folder.iterdir()):
            raise ContestError(f"{folder} is not empty; a lane's folder must hold only its own task")
        rules = game.rules()
        task = task_text(game, settings, round_number)
        (folder / "RULES.md").write_text(rules, encoding="utf-8")
        (folder / "TASK.md").write_text(task, encoding="utf-8")
        marker = {"game": game.name, "lane": lane, "round": round_number}
        (folder / MARKER_FILE).write_text(json.dumps(marker), encoding="utf-8")
        files = ["RULES.md", "TASK.md", MARKER_FILE]
        if round_number:
            last = rounds(state_dir, game.name, lane)[-1]
            shutil.copyfile(last["path"], folder / "previous_bot.py")
            plan = {key: last.get(key) for key in ("plan", "claims", "forecast")}
            (folder / "previous_plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
            results = own_results(state_dir, game.name, lane, last["round"])
            (folder / "my_results.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
            (folder / "my_matches").mkdir()
            logs = store.logs_dir(state_dir, game.name, lane, last["round"])
            for path in sorted(logs.glob("match-*.json")) if logs.is_dir() else ():
                shutil.copyfile(path, folder / "my_matches" / path.name)
            files += ["previous_bot.py", "previous_plan.json", "my_results.json", "my_matches/"]
    except OSError as exc:
        raise ContestError(f"cannot prepare {folder}: {exc}") from exc
    return Prepared(folder, round_number, tuple(files), PROMPT.format(task=task, rules=rules))


def prepared_for(folder: Path) -> dict | None:
    """The marker ``prepare`` left in a folder; None when there is none."""
    return _load(Path(folder) / MARKER_FILE)


# --- what a lane hands in ----------------------------------------------------------------


def _read_small(path: Path) -> str | None:
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_size > MAX_BYTES:
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


def _plan(document: Any, game: Game) -> tuple[dict, list[str]]:
    """The plan's three parts, with anything unusable left out and named."""
    notes: list[str] = []
    if not isinstance(document, dict):
        return {"plan": "", "claims": {}, "forecast": {}}, ["no plan was handed in"]
    known = {probe.name for probe in game.probes()}
    claims = {}
    raw = document.get("claims")
    for name, value in raw.items() if isinstance(raw, dict) else ():
        if name in known and isinstance(value, bool):
            claims[name] = value
        else:
            notes.append(f"claim '{ledger.text(name, 40)}' is not a known habit with true or false")
    forecast = {}
    raw = document.get("forecast")
    for name in ("random", "greedy"):
        value = raw.get(name) if isinstance(raw, dict) else None
        if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1:
            forecast[name] = float(value)
        else:
            notes.append(f"no usable forecast for '{name}'")
    plan = document.get("plan")
    if not isinstance(plan, str) or not plan.strip():
        notes.append("no plan text")
    return {"plan": ledger.text(plan, 1500) if isinstance(plan, str) else "", "claims": claims,
            "forecast": forecast}, notes


def collect(
    game: Game, lane: str, folder: Path | None, reply: str = "", *, state_dir: Path, settings: ArenaSettings,
    clock: Callable[[], datetime], how: str, model: str = "", tokens: int | None = None, seconds: float | None = None,
) -> dict:
    """Take the hand-in from the folder (or, failing that, from the reply), check it and store
    it. A rejected hand-in is stored as rejected and does not become the lane's bot."""
    if not store.NAME.fullmatch(lane):
        raise ContestError(f"'{lane}' is not a usable lane name (letters, digits, '-' and '_')")
    round_number = next_round(state_dir, game.name, lane)
    if round_number > settings.rounds(game):
        raise ContestError(f"{lane} has used its {settings.rounds(game)} revisions of {game.name}")
    source = _read_small(Path(folder) / BOT_FILE) if folder is not None else None
    if source is None:
        blocks = _PYTHON_BLOCK.findall(reply or "")
        source = blocks[-1] if blocks else None
    document = None
    text = _read_small(Path(folder) / PLAN_FILE) if folder is not None else None
    if text is not None:
        try:
            document = json.loads(text)
        except ValueError:
            document = None
    if document is None:
        document = _last_json_object(_PYTHON_BLOCK.sub("", reply or ""))
    plan, notes = _plan(document, game)
    cap = settings.cap(game)
    if source is None:
        size, problems = None, [f"no {BOT_FILE} was handed in"]
    else:
        size, problems = check_source(source, cap)
    record = {
        "time": clock().isoformat(), "lane": lane, "game": game.name, "round": round_number, "how": how,
        "model": model, "tokens": tokens, "seconds": None if seconds is None else round(seconds, 1), "cap": cap,
        "size": None if size is None else {"tokens": size.tokens, "lines": size.lines},
        "accepted": not problems, "problems": [ledger.text(problem, 200) for problem in problems][:20],
        "plan_notes": notes[:20], **plan,
    }
    base = store.bots_dir(state_dir, game.name, lane)
    try:
        base.mkdir(parents=True, exist_ok=True)
        stem = f"r{round_number}" if not problems else f"rejected-{len(list(base.glob('rejected-*.json'))) + 1}"
        if source is not None:
            (base / f"{stem}.py").write_text(source[:MAX_BYTES], encoding="utf-8", newline="\n")
        (base / f"{stem}.json").write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError as exc:
        raise ContestError(f"cannot store the hand-in: {exc}") from exc
    return record


def write(
    game: Game, lane: str, adapter: AgentAdapter, *, model: str = "", state_dir: Path, settings: ArenaSettings,
    clock: Callable[[], datetime], scratch_parent: Path,
) -> dict:
    """One bot-writing call to the lane's CLI. A failed call records nothing."""
    try:
        root = Path(tempfile.mkdtemp(prefix="trefoil-arena-write-", dir=scratch_parent))
    except OSError as exc:
        raise ContestError(f"no scratch folder: {exc}") from exc
    try:
        prepared = prepare(game, lane, root / "sandbox", state_dir=state_dir, settings=settings)
        git(prepared.folder, "init", "-q")  # so a CLI treats the folder as its own project
        result = adapter.run(RunRequest(
            prompt=prepared.prompt, cwd=prepared.folder, job_dir=root / "job", canary=True,
            timeout_s=settings.write_timeout_seconds, model=model,
        ))
        if not result.ok:
            reason = result.error or ("timed out" if result.timed_out else f"exit code {result.exit_code}")
            raise ContestError(f"the {lane} run failed ({reason}); nothing was recorded")
        return collect(
            game, lane, prepared.folder, result.final_text, state_dir=state_dir, settings=settings, clock=clock,
            how="cli", model=result.model or model, tokens=result.tokens_used, seconds=result.duration_s,
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)
