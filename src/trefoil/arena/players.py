"""Who sits in a seat: a baseline function, a written bot in its own process, or a lane's
official CLI asked for every decision (live play, kept for a few matches as a comparison)."""

from __future__ import annotations

import json
import shutil
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from trefoil.adapters.base import AgentAdapter, RunRequest
from trefoil.arena.game import Bot, Game, View
from trefoil.arena.sandbox import BotProcess, MemoryLimitUnavailable
from trefoil.canary.tasks import _last_json_object
from trefoil.gitutil import git
from trefoil.ledger import text

BASELINE = "baseline"
BOT = "bot"
LIVE = "live"


class PlayerFailure(Exception):
    """A live call could not be made (no quota, a CLI error), or a bot's process could not be
    given its memory limit (D79). The match says nothing about the model, so it is abandoned
    and never recorded."""


@dataclass
class Answer:
    """One reply to one view. ``actions`` holds what the player gave, unchecked: the referee
    decides whether it is legal. A ``problem`` means there is no usable answer."""

    actions: list[Any] = field(default_factory=list)
    problem: str = ""  # "", "timeout", "crash", "memory", "dead", "bad answer", "error: ...", "call cap"
    note: str = ""
    claims: Sequence[str] = ()
    considered: Sequence[Any] = ()
    ms: float = 0.0
    tokens: int | None = None
    asked: bool = True  # False when no call was made (a stopped bot, the call cap)


class Player:
    kind = BASELINE

    def __init__(self, label: str, lane: str = "", round_number: int | None = None):
        self.label = label
        self.lane = lane
        self.round = round_number

    def begin(self, game: Game, seed: int, seat: int) -> None:
        """Called once before the match."""

    def decide(self, view: View) -> Answer:
        raise NotImplementedError

    def end(self) -> None:
        """Called once after the match, whatever happened."""


class FunctionPlayer(Player):
    """A trusted function run in this process: the baselines, and bots in tests."""

    def __init__(self, label: str, function: Bot, lane: str = "", round_number: int | None = None,
                 kind: str = BASELINE):
        super().__init__(label, lane, round_number)
        self.function = function
        self.kind = kind

    def decide(self, view: View) -> Answer:
        started = time.perf_counter()
        try:
            action = self.function(view)
        except Exception as exc:  # a baseline's bug is a result too, not the run's end
            taken = (time.perf_counter() - started) * 1000
            return Answer(problem=f"error: {type(exc).__name__}: {exc}"[:200], ms=taken)
        return Answer([action], ms=(time.perf_counter() - started) * 1000)


class BotPlayer(Player):
    """A handed-in bot. One process per match, started with the match seed. After a timeout,
    a crash, going over its memory limit or a failed start it is not asked again in that
    match: the referee plays the game's fallback for it and counts each one. A bot whose
    memory limit cannot be set is not played at all (``PlayerFailure``)."""

    kind = BOT

    def __init__(self, label: str, path: Path, *, lane: str = "", round_number: int | None = None,
                 move_ms: int = 250, load_ms: int = 5000, memory_mb: int = 256):
        super().__init__(label, lane, round_number)
        self.process = BotProcess(Path(path), move_ms=move_ms, load_ms=load_ms, memory_mb=memory_mb)
        self._pending = ""
        self._down = True

    def begin(self, game: Game, seed: int, seat: int) -> None:
        try:
            self._pending = self.process.start(seed)
        except MemoryLimitUnavailable as exc:
            raise PlayerFailure(str(exc)) from exc
        self._down = bool(self._pending)

    def decide(self, view: View) -> Answer:
        if self._pending:  # the failed start is reported once, as the first answer
            problem, self._pending = self._pending, ""
            return Answer(problem=problem)
        if self._down:
            return Answer(problem="dead", asked=False)
        reply = self.process.ask(view)
        if reply.problem in ("timeout", "crash", "memory", "dead"):
            self._down = True
        return Answer([] if reply.problem else [reply.action], problem=reply.problem, ms=reply.ms)

    def end(self) -> None:
        self.process.close()


class RelayPlayer(Player):
    """A lane's bots of every round, for a game played in months (``Game.relay``): the bot of
    round N answers in month N+1 and the newest one in every later month. Each is its own
    process, started when its month comes, so an older bot never sees a later month."""

    kind = BOT

    def __init__(self, label: str, bots: Sequence[Player], *, lane: str = "", round_number: int | None = None):
        super().__init__(label, lane, round_number)
        self.bots = list(bots)
        self._begun: dict[int, Player] = {}
        self._match: tuple[Game, int, int] | None = None

    def begin(self, game: Game, seed: int, seat: int) -> None:
        self._begun = {}
        self._match = (game, seed, seat)

    def decide(self, view: View) -> Answer:
        month = view.get("month")
        index = min(month, len(self.bots) - 1) if isinstance(month, int) and month >= 0 else len(self.bots) - 1
        bot = self._begun.get(index)
        if bot is None:
            bot = self._begun[index] = self.bots[index]
            bot.begin(*self._match)
        return bot.decide(view)

    def end(self) -> None:
        begun, self._begun = self._begun, {}
        for bot in begun.values():
            try:
                bot.end()
            except Exception:  # closing one bot must not keep the others open
                pass


class HybridPlayer(Player):
    """A written bot that hands the decision to its lane's CLI whenever the view gives it the
    named role. For a game where one seat may change its mind every day while the others are
    held to what they wrote: each of those decisions is one call."""

    kind = LIVE

    def __init__(self, label: str, bot: Player, live: Player, *, role: str, lane: str = ""):
        super().__init__(label, lane, None)
        self.bot, self.live, self.role = bot, live, role

    def begin(self, game: Game, seed: int, seat: int) -> None:
        self.bot.begin(game, seed, seat)
        self.live.begin(game, seed, seat)

    def decide(self, view: View) -> Answer:
        if view.get("role") == self.role:
            answer = self.live.decide(view)
            if answer.problem != "call cap":
                return answer
        return self.bot.decide(view)

    def end(self) -> None:
        try:
            self.bot.end()
        finally:
            self.live.end()


LIVE_ANSWER = """\
## Answer

Answer with one JSON object and nothing else:

    {"action": <an index into "legal", one of its objects, or an answer the rules describe>, "why": "<one line>",
     "claims": [<names of the habits below that this move shows>],
     "considered": [<indices of other legal actions you weighed>]}

To play several actions in a row without being asked again, give "actions": [<action objects>]
in place of "action"; the run stops at the first one that is not legal when its turn comes.
An answer that is not legal is replaced by the game's safe default and counted.
Do not use the network. Everything you may know is in this message."""


def live_prompt(rules: str, view: View, habits: Sequence[tuple[str, str]]) -> str:
    lines = [
        "You are playing one seat of the game below. A referee process holds the real state; you see only your own",
        'view: the position, "legal" (your options), "events" (what happened since your last decision) and',
        '"history" (your recent decisions).', "", rules.strip(), "", "## Your view now", "",
        json.dumps(view, ensure_ascii=False, sort_keys=True), "", LIVE_ANSWER,
    ]
    if habits:
        lines += ["", "Habits you may claim:"] + [f"- {name}: {about}" for name, about in habits]
    return "\n".join(lines) + "\n"


class LivePlayer(Player):
    """A lane asked for every decision through its official CLI, in a scratch folder outside
    the project. Each decision is one call, so a match has a call cap."""

    kind = LIVE

    def __init__(self, label: str, adapter: AgentAdapter, *, lane: str, model: str = "", scratch_parent: Path,
                 timeout_s: float = 300, max_calls: int = 150):
        super().__init__(label, lane, None)
        self.adapter = adapter
        self.model = model
        self.scratch_parent = Path(scratch_parent)
        self.timeout_s = timeout_s
        self.max_calls = max_calls
        self.calls = 0
        self._rules = ""
        self._habits: list[tuple[str, str]] = []
        self._root: Path | None = None

    def begin(self, game: Game, seed: int, seat: int) -> None:
        self.calls = 0
        self._rules = game.rules()
        self._habits = [(probe.name, probe.text) for probe in game.probes()]
        try:
            self._root = Path(tempfile.mkdtemp(prefix="trefoil-arena-live-", dir=self.scratch_parent))
            (self._root / "sandbox").mkdir()
            (self._root / "sandbox" / "RULES.md").write_text(self._rules, encoding="utf-8")
        except OSError as exc:
            raise PlayerFailure(f"no scratch folder: {exc}") from exc
        git(self._root / "sandbox", "init", "-q")  # so a CLI treats the folder as its own project

    def decide(self, view: View) -> Answer:
        if self._root is None:
            raise PlayerFailure("the live player was not started")
        if self.calls >= self.max_calls:
            return Answer(problem="call cap", asked=False)
        self.calls += 1
        sandbox = self._root / "sandbox"
        try:
            (sandbox / "view.json").write_text(json.dumps(view, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError as exc:
            raise PlayerFailure(f"cannot write the view: {exc}") from exc
        result = self.adapter.run(RunRequest(
            canary=True, prompt=live_prompt(self._rules, view, self._habits), cwd=sandbox,
            job_dir=self._root / "job", timeout_s=self.timeout_s, model=self.model,
        ))
        if not result.ok:
            raise PlayerFailure(result.error or ("timed out" if result.timed_out else f"exit code {result.exit_code}"))
        ms = result.duration_s * 1000
        document = _last_json_object(result.final_text)
        if document is None:
            return Answer(problem="bad answer", ms=ms, tokens=result.tokens_used)
        several = document.get("actions")
        if isinstance(several, list) and several:
            actions = list(several)[:20]
        elif "action" in document:
            actions = [document["action"]]
        else:
            return Answer(problem="bad answer", ms=ms, tokens=result.tokens_used)
        claims = document.get("claims")
        considered = document.get("considered")
        return Answer(
            actions, note=text(document.get("why"), 200),
            claims=[item for item in claims if isinstance(item, str)][:12] if isinstance(claims, list) else (),
            considered=list(considered)[:12] if isinstance(considered, list) else (),
            ms=ms, tokens=result.tokens_used,
        )

    def end(self) -> None:
        root, self._root = self._root, None
        if root is not None:
            shutil.rmtree(root, ignore_errors=True)
