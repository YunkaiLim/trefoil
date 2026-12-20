"""The arena's sandbox, referee and schedule: a toy game for the logic, then every real game once."""

import copy
import importlib.util
import json
import subprocess
import sys
import time
from datetime import datetime, timezone

import pytest

from trefoil import ledger
from trefoil.arena import _botproc, games, referee, sandbox, store
from trefoil.arena.game import Game, Probe, random_bot
from trefoil.arena.players import BASELINE, BOT, Answer, BotPlayer, FunctionPlayer, Player, PlayerFailure
from trefoil.arena.sandbox import BotProcess, MemoryLimitUnavailable, check_source

SLOW = 8000  # a generous clock, so a busy CI machine does not turn a good bot into a timeout


def clock():
    return datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


class Toy(Game):
    """Add 1 or 2 on your turn; whoever reaches the target first wins. Alone, fewer moves score more."""

    name = "toy"
    title = "Toy count"
    token_cap = 200
    revisions = 2
    max_decisions = 30

    def __init__(self, seats=2, target=6):
        self.seats = seats
        self.target = target

    def rules(self):
        return "# Toy count\n\nAdd 1 or 2 on your turn. Reach the target first.\n"

    def new(self, seed):
        return {"seed": seed, "turn": 0, "totals": [0] * self.seats, "notes": [], "moves": 0}

    def to_move(self, state):
        return None if max(state["totals"]) >= self.target else state["turn"]

    def legal(self, state):
        return [{"add": 2}, {"add": 1}, {"pass": True}]

    def apply(self, state, action, note=""):
        seat = state["turn"]
        state["totals"][seat] += action.get("add", 0)
        state["notes"].append(note)
        state["moves"] += 1
        state["turn"] = (seat + 1) % self.seats
        return [
            {"kind": "move", "seat": seat, "text": f"seat {seat} played {json.dumps(action)}"},
            {"kind": "secret", "seat": seat, "private": seat, "text": f"only seat {seat} sees this"},
        ]

    def view(self, state, seat):
        view = {"seat": seat, "totals": list(state["totals"]), "target": self.target}
        if self.to_move(state) == seat:
            view["legal"] = self.legal(state)
        return view

    def result(self, state):
        return None if max(state["totals"]) < self.target else {**self.adjudicate(state), "reason": "target reached"}

    def adjudicate(self, state):
        totals = state["totals"]
        if self.seats == 1:
            scores = [min(1.0, self.target / (2 * state["moves"])) if totals[0] >= self.target else 0.0]
        else:
            scores = [1.0 if total == max(totals) else 0.0 for total in totals]
        return {
            "scores": scores, "ranking": sorted(range(self.seats), key=lambda seat: -totals[seat]), "reason": "stopped",
            "detail": {"totals": list(totals), "moves": state["moves"], "notes": list(state["notes"])},
        }

    def clone(self, state):
        return copy.deepcopy(state)

    def evaluate(self, state, seat):
        return min(1.0, state["totals"][seat] / self.target)

    def baselines(self):
        return {"random": random_bot, "greedy": lambda view: view["legal"][0]}

    def probes(self):
        def adds_two(view, action):
            return None if "pass" in action else action.get("add") == 2

        return [Probe("adds_two", "adds two whenever it adds", adds_two)]


GAME = Toy()  # lets a test register this module as a game


def fixed(label, *answers, kind=BASELINE):
    """A player that gives the listed answers in turn, then keeps giving the last one."""
    left = list(answers)
    return FunctionPlayer(label, lambda view: left.pop(0) if len(left) > 1 else left[0], kind=kind)


class Scripted(Player):
    def __init__(self, label, answers):
        super().__init__(label)
        self.answers = list(answers)
        self.views = []

    def decide(self, view):
        self.views.append(view)
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def write_bot(tmp_path, source, name="bot.py"):
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    return path


# --- the checker and the bot process -------------------------------------------------------------

GOOD_BOT = "def choose(view):\n    return 0\n"


def test_checker_accepts_a_small_bot_and_names_each_problem():
    size, problems = check_source(GOOD_BOT, 50)
    assert problems == [] and size.tokens > 0
    assert any("cap" in problem or "tokens" in problem for problem in check_source(GOOD_BOT, 3)[1])
    assert check_source("import os\n" + GOOD_BOT, 50)[1]
    assert check_source("def choose(view):\n    return open('x')\n", 50)[1]
    assert check_source("def choose(view):\n    return ().__class__\n", 50)[1]
    assert check_source("def pick(view):\n    return 0\n", 50)[1]
    assert check_source("def choose(:\n", 50)[1]


def test_checker_lets_a_class_call_its_parent_initializer():
    source = (
        "class Base:\n    def __init__(self):\n        self.n = 0\n"
        "class Mine(Base):\n    def __init__(self):\n        super().__init__()\n"
        "state = Mine()\ndef choose(view):\n    state.n += 1\n    return state.n % 2\n"
    )
    assert check_source(source, 200)[1] == []


def test_bot_process_answers_and_keeps_its_state_for_a_match(tmp_path):
    source = ("import random\ncalls = []\ndef choose(view):\n    calls.append(1)\n"
              "    return [len(calls), random.random()]\n")
    process = BotProcess(write_bot(tmp_path, source), move_ms=SLOW, load_ms=SLOW)
    try:
        assert process.start(7) == ""
        first, second = process.ask({"legal": [1]}), process.ask({"legal": [1]})
        assert (first.problem, first.action[0], second.action[0]) == ("", 1, 2)
        assert process.start(7) == ""  # a new match: fresh globals, and the same seed gives the same draws
        again = process.ask({"legal": [1]})
        assert again.action == first.action
    finally:
        process.close()


def test_a_looping_bot_is_stopped_at_its_clock_and_stays_stopped(tmp_path):
    source = "def choose(view):\n    while True:\n        pass\n"
    process = BotProcess(write_bot(tmp_path, source), move_ms=300, load_ms=SLOW)
    try:
        assert process.start(1) == ""
        assert process.ask({"legal": [1]}).problem == "timeout"
        assert process.ask({"legal": [1]}).problem == "dead"
    finally:
        process.close()


def test_a_bot_that_raises_or_breaks_the_rules_is_an_error_not_a_crash(tmp_path):
    path = write_bot(tmp_path, "def choose(view):\n    raise ValueError('x')\n")
    raising = BotProcess(path, move_ms=SLOW, load_ms=SLOW)
    importing = BotProcess(write_bot(tmp_path, "import os\n" + GOOD_BOT, "os.py"), move_ms=SLOW, load_ms=SLOW)
    try:
        assert raising.start(1) == ""
        assert raising.ask({"legal": [1]}).problem.startswith("error: ValueError")
        assert raising.ask({"legal": [1]}).problem.startswith("error")  # still alive, still asked
        assert "import" in importing.start(1)
    finally:
        raising.close()
        importing.close()


HOG = "def choose(view):\n    return len([0] * (400 * 1024 * 1024))\n"  # a 3.2 GB list on a 64-bit Python
GROWER = "kept = []\ndef choose(view):\n    while True:\n        kept.append(' ' * 1048576)\n"  # and it keeps it
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="the job object is Windows only")


def test_a_bot_over_its_memory_limit_is_stopped_on_every_platform(tmp_path):
    process = BotProcess(write_bot(tmp_path, HOG), move_ms=SLOW, load_ms=SLOW, memory_mb=128)
    try:
        assert process.start(1) == "" and process.memory_limited
        assert process.ask({"legal": [1]}).problem == "memory"
        assert process.ask({"legal": [1]}).problem == "dead"  # stopped, like a bot over its clock
    finally:
        process.close()


@windows_only
@pytest.mark.parametrize("source", [HOG, GROWER], ids=["one block", "step by step"])
def test_on_windows_a_bot_over_its_memory_limit_is_stopped_and_counted_as_a_crash(tmp_path, source):
    player = BotPlayer("hog@r0", write_bot(tmp_path, source), lane="hog", round_number=0, move_ms=SLOW,
                       load_ms=SLOW, memory_mb=128)
    out = referee.play(Toy(seats=1), [player], 1, record=True)  # the referee plays the match to its end
    tally = out["seats"][0]
    assert (tally["crashes"], tally["errors"], tally["timeouts"], tally["asked"]) == (1, 0, 0, 1)
    assert tally["fallbacks"] == tally["decisions"] == out["decisions"] > 1  # never asked again that match
    assert out["record"]["decisions"][0][0]["problem"] == "memory"


@windows_only
def test_on_windows_a_referee_slow_to_fill_the_job_still_gets_the_interpreter_into_it(tmp_path, monkeypatch):
    # A virtual environment's python.exe is a launcher that starts the real interpreter at once. Put in
    # the job after the start, that interpreter escaped the limit with 5 ms of delay; started suspended,
    # nothing runs before it joins.
    from trefoil.arena import winjob

    adopt = winjob.Job.adopt
    monkeypatch.setattr(winjob.Job, "adopt", lambda job, proc: (time.sleep(0.05), adopt(job, proc))[1])
    process = BotProcess(write_bot(tmp_path, HOG), move_ms=SLOW, load_ms=SLOW, memory_mb=128)
    try:
        assert process.start(1) == ""
        assert process.ask({"legal": [1]}).problem == "memory"
    finally:
        process.close()


def _ended(pid, seconds=10):
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return True  # no such process any more
    try:
        return kernel32.WaitForSingleObject(ctypes.c_void_p(handle), int(seconds * 1000)) == 0
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


@windows_only
def test_on_windows_the_bot_and_what_it_started_die_with_the_process_that_holds_the_job(tmp_path):
    # A virtual environment's python.exe is a launcher, so each "python" below is two processes; the
    # pids printed are the interpreters', the processes a job joined after the start would miss.
    script = tmp_path / "holder.py"
    script.write_text(
        "import os, subprocess, sys\n"
        "from trefoil.arena import winjob\n"
        "job = winjob.Job(64)\n"
        "sleeper = 'import os, time; print(os.getpid(), flush=True); time.sleep(60)'\n"
        "inner = ('import os, subprocess, sys, time; c = subprocess.Popen([sys.executable, \"-c\", %r], '\n"
        "         'stdout=subprocess.PIPE, text=True); print(os.getpid(), c.stdout.readline().strip(), flush=True); '\n"
        "         'time.sleep(60)') % sleeper\n"
        "bot = subprocess.Popen([sys.executable, '-c', inner], stdout=subprocess.PIPE, text=True,\n"
        "                       creationflags=job.creationflags)\n"
        "job.adopt(bot)\n"
        "print(bot.pid, bot.stdout.readline().strip(), flush=True)\n"
        "os._exit(0)  # no close(): the end of the process that holds the job closes it\n",
        encoding="utf-8")
    done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60)
    pids = [int(pid) for pid in done.stdout.split()]
    assert len(pids) == 3, done.stdout + done.stderr
    assert all(_ended(pid) for pid in pids)


class NoJob:
    def __init__(self, memory_mb):
        raise OSError("job objects are turned off here")


class UnadoptableJob:
    creationflags = 0
    closed = 0

    def __init__(self, memory_mb):
        pass

    def adopt(self, proc):
        raise OSError("AssignProcessToJobObject failed")

    def close(self):
        UnadoptableJob.closed += 1


@pytest.mark.parametrize("job, why", [(NoJob, "job objects are turned off"), (UnadoptableJob, "AssignProcess")])
def test_a_bot_without_its_memory_limit_is_not_started_and_the_run_stops_unrecorded(tmp_path, monkeypatch, job, why):
    monkeypatch.setattr(UnadoptableJob, "closed", 0)
    monkeypatch.setattr(sandbox, "_WINDOWS", True)  # the Windows path, on any OS: the job is a stand-in
    monkeypatch.setattr(sandbox, "_new_job", job)
    bot = write_bot(tmp_path, GOOD_BOT)
    process = BotProcess(bot, move_ms=SLOW, load_ms=SLOW)
    with pytest.raises(MemoryLimitUnavailable, match=f"memory limit of 256 MB on this computer .*{why}"):
        process.start(1)
    assert process._proc is None and process._job is None and not process.memory_limited
    assert UnadoptableJob.closed == (job is UnadoptableJob)  # a job that was made is closed again
    with pytest.raises(PlayerFailure, match="memory limit"):
        BotPlayer("x@r0", bot).begin(Toy(), 1, 0)
    entrants = [referee.Entrant("x@r0", BOT, lambda: BotPlayer("x@r0", bot, lane="x", round_number=0), lane="x",
                                round=0)]
    summary = referee.tournament(Toy(seats=1), entrants, [1], state_dir=tmp_path, clock=clock)
    assert summary.matches == 0 and "memory limit of 256 MB" in summary.abandoned
    assert not store.matches_path(tmp_path).exists()


def test_a_child_that_cannot_set_its_own_limit_says_why(monkeypatch):
    monkeypatch.setitem(sys.modules, "resource", None)
    assert _botproc._limit_memory(64) == "this Python has no resource module"


@pytest.mark.skipif(importlib.util.find_spec("resource") is not None, reason="this Python can set RLIMIT_AS itself")
def test_a_child_that_cannot_set_its_own_limit_never_runs_the_bot(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "_WINDOWS", False)  # leave the limit to the child, which has no way to set one here
    process = BotProcess(write_bot(tmp_path, "while True:\n    pass\n" + GOOD_BOT), move_ms=SLOW, load_ms=SLOW)
    with pytest.raises(MemoryLimitUnavailable, match="no resource module"):
        process.start(1)  # an answer, not a timeout: the endless top level never ran
    assert process._proc is None


# --- the referee ---------------------------------------------------------------------------------


def test_referee_resolves_indices_objects_and_reasons_and_counts_what_is_not_legal():
    game = Toy(target=4)
    first = fixed("a", 1, {"add": 2, "why": "to win"}, "nonsense", 7, {"add": 9}, True)
    out = referee.play(game, [first, fixed("b", {"pass": True})], 3, record=True)
    mine = out["seats"][0]
    # a: +1, +2 (reason kept), then four answers that are not legal: each is the fallback (pass)
    assert out["detail"]["notes"][:3] == ["", "", "to win"]
    assert out["stopped"] and out["decisions"] == game.max_decisions
    assert mine["illegal"] == mine["fallbacks"] == mine["decisions"] - 2 and mine["own"] == 2
    decisions = out["record"]["decisions"][0]
    assert decisions[1]["note"] == "to win" and decisions[2]["problem"] == "illegal"
    assert decisions[2]["action"] == {"pass": True} and "legal" not in decisions[0]["view"]
    assert out["seats"][1]["illegal"] == 0 and out["scores"] == [1.0, 0.0]


def test_events_reach_the_right_seat_only_and_history_follows():
    players = [Scripted("a", [Answer([1])]), Scripted("b", [Answer([1])])]
    referee.play(Toy(target=3), players, 1)
    first, second = players[0].views, players[1].views
    assert first[0]["events"] == [] and first[0]["history"] == []
    kinds = [(event["kind"], event["seat"]) for event in second[0]["events"]]
    assert kinds == [("move", 0)]  # b sees a's move, not a's secret
    assert [(event["kind"], event["seat"]) for event in first[1]["events"]] == [("move", 0), ("secret", 0), ("move", 1)]
    assert all("private" not in event for view in first + second for event in view["events"])
    assert first[1]["history"] == [{"n": 0, "action": {"add": 1}}]


def test_probes_analysis_and_problem_tallies():
    game = Toy()
    out = referee.play(game, [fixed("two", 0), fixed("one", 1)], 1, analyze=True)
    two, one = out["seats"]
    assert two["probes"]["adds_two"] == [two["decisions"], two["decisions"]]
    assert one["probes"]["adds_two"] == [0, one["decisions"]]
    assert two["best"] == two["analyzed"] == two["decisions"] and two["regret"] == 0
    assert one["blunders"] == one["analyzed"] and one["regret"] == pytest.approx(one["analyzed"] / 6)
    slow = Scripted("slow", [Answer(problem="timeout"), Answer(problem="dead", asked=False)])
    broken = Scripted("broken", [Answer(problem="error: Boom"), Answer(problem="crash"),
                                 Answer(problem="call cap", asked=False)])
    out = referee.play(game, [slow, broken], 1)
    slow_tally, broken_tally = out["seats"]
    assert (slow_tally["timeouts"], slow_tally["asked"], slow_tally["fallbacks"]) == (1, 1, slow_tally["decisions"])
    assert (broken_tally["errors"], broken_tally["crashes"]) == (1, 1)
    assert broken_tally["capped"] == broken_tally["decisions"] - 2 and out["stopped"]


def test_a_run_of_actions_is_played_without_asking_until_one_is_not_legal():
    planner = Scripted("planner", [Answer([{"add": 1}, {"add": 1}, {"add": 5}, {"add": 2}], note="plan"), Answer([0])])
    out = referee.play(Toy(target=5), [planner, fixed("b", {"pass": True})], 1)
    # asked once for three turns' worth; the third queued action is not legal, so it is asked again
    assert len(planner.views) == 3 and out["seats"][0]["illegal"] == 0
    assert out["seats"][0]["asked"] == 3 and out["scores"][0] == 1.0


def test_a_live_claim_and_the_alternatives_it_weighed_are_checked():
    class Live(Scripted):
        kind = "live"

    talker = Live("talker", [Answer([1], claims=["adds_two"], considered=[0, 1, 9, {"pass": True}], tokens=11)])
    out = referee.play(Toy(target=2), [talker, fixed("b", {"pass": True})], 1)
    mine = out["seats"][0]
    assert mine["claims"] == [0, 2] and mine["considered"] == [4, 2]  # two decisions, two real alternatives each
    assert (mine["tokens"], mine["token_calls"]) == (22, 2)


def test_a_written_bot_plays_through_the_referee_and_a_timeout_costs_the_rest_of_the_match(tmp_path):
    good = write_bot(
        tmp_path, "def choose(view):\n    a = dict(view['legal'][0])\n    a['why'] = 'fast'\n    return a\n", "good.py")
    stuck = write_bot(
        tmp_path, "n = [0]\ndef choose(view):\n    n[0] += 1\n    while n[0] > 1:\n        pass\n    return 1\n",
        "stuck.py")
    players = [BotPlayer("good@r0", good, lane="good", round_number=0, move_ms=SLOW, load_ms=SLOW),
               BotPlayer("stuck@r0", stuck, lane="stuck", round_number=0, move_ms=300, load_ms=SLOW)]
    out = referee.play(Toy(), players, 5)
    good_tally, stuck_tally = out["seats"]
    assert out["scores"] == [1.0, 0.0] and out["detail"]["notes"][0] == "fast"
    assert good_tally["fallbacks"] == 0 and good_tally["ms"] > 0
    assert (stuck_tally["own"], stuck_tally["timeouts"], stuck_tally["asked"]) == (1, 1, 2)
    assert stuck_tally["fallbacks"] == stuck_tally["decisions"] - 1


def test_a_bot_that_cannot_start_is_reported_once_and_never_asked(tmp_path):
    broken = write_bot(tmp_path, "raise RuntimeError('at load')\ndef choose(view):\n    return 0\n")
    player = BotPlayer("broken@r0", broken, move_ms=SLOW, load_ms=SLOW)
    out = referee.play(Toy(seats=1), [player], 1)
    assert out["seats"][0]["errors"] == 1 and out["seats"][0]["asked"] == 1
    assert out["seats"][0]["fallbacks"] == out["decisions"] == Toy.max_decisions and out["scores"] == [0.0]


# --- the schedule and a run ----------------------------------------------------------------------


def entrant(label, kind=BOT, newest=True, answer=0):
    lane, _, round_text = label.partition("@r")
    return referee.Entrant(label, kind, lambda: fixed(label, answer, kind=kind), lane=lane if kind == BOT else "",
                           round=int(round_text) if round_text else None, newest=newest)


def field(game):
    return referee.baseline_entrants(game) + [
        entrant("a@r0", newest=False, answer=1), entrant("a@r1"), entrant("b@r0", answer=1)]


def test_schedule_alone_every_entrant_meets_every_seed():
    plan = referee.schedule(1, field(Toy(seats=1)), [1, 2, 3])
    assert len(plan) == 5 * 3 and all(len(order) == 1 for _, order in plan)


def test_schedule_for_two_every_pair_both_orders_and_older_bots_meet_only_baselines():
    entrants = field(Toy())
    plan = referee.schedule(2, entrants, [1, 2])
    labels = [tuple(entrants[index].label for index in order) for _, order in plan]
    assert len(plan) == (6 + 2) * 2 * 2  # six pairs of the four current, the old bot against two baselines
    assert labels.count(("a@r1", "b@r0")) == labels.count(("b@r0", "a@r1")) == 2
    assert all({"random", "greedy"} & set(pair) for pair in labels if "a@r0" in pair)
    assert labels.count(("a@r0", "greedy")) == labels.count(("greedy", "a@r0")) == 2


def test_schedule_for_three_every_triple_in_three_rotations_and_padding():
    game = Toy(seats=3)
    entrants = field(game)
    plan = referee.schedule(3, entrants, [1])
    assert len(plan) == (4 + 1) * 3  # four triples of the four current, the old bot with both baselines
    for seat in range(3):
        assert sum(entrants[order[seat]].label == "a@r1" for _, order in plan) == 3  # each seat equally often
    padded = referee.padded(game, referee.baseline_entrants(game))
    assert [item.label for item in padded] == ["random", "greedy", "greedy#2"]
    assert len(referee.schedule(3, padded, [1, 2])) == 6


def test_a_run_writes_one_ledger_row_per_match_own_logs_and_replays(tmp_path):
    game = Toy()
    seen = []
    summary = referee.tournament(game, field(game), [1, 2, 3, 4], state_dir=tmp_path, clock=clock, analyze_every=2,
                                 log_samples=4, progress=lambda done, of: seen.append((done, of)))
    rows, bad = ledger.read(store.matches_path(tmp_path))
    assert bad == 0 and len(rows) == summary.matches == 64 and seen[-1] == (64, 64)
    row = next(row for row in rows if [seat["label"] for seat in row["seats"]] == ["a@r1", "b@r0"])
    assert {"time", "run", "game", "mode", "seed", "decisions", "reason", "seats", "detail"} <= set(row)
    assert (row["mode"], row["game"], row["run"]) == ("bots", "toy", summary.run)
    first, second = row["seats"]
    assert (first["kind"], first["lane"], first["round"], first["score"], first["rank"]) == ("bot", "a", 1, 1.0, 1)
    assert second["rank"] == 2 and "illegal" not in first and first["probes"] == {"adds_two": [3, 3]}
    assert sum(1 for row in rows if row.get("analyzed")) == 32 and "regret" in second
    logs = sorted(store.logs_dir(tmp_path, "toy", "a", 1).glob("match-*.json"))
    assert len(logs) == 4 and summary.logs == 8 and not store.logs_dir(tmp_path, "toy", "a", 0).exists()
    log = json.loads(logs[0].read_text(encoding="utf-8"))
    assert "you" in log["table"] and not {"b@r0", "a@r1"} & set(log["table"])  # other lanes are only "rival"
    assert log["decisions"][0]["action"] == {"add": 2} and "view" in log["decisions"][0]
    assert all(event["kind"] != "secret" or event["seat"] == log["your_seat"]
               for decision in log["decisions"] for event in decision["events"])
    replays = sorted(store.replays_dir(tmp_path, "toy").glob("*.json"))
    assert len(replays) == len(summary.replays) == 2
    replay = json.loads(replays[0].read_text(encoding="utf-8"))
    assert set(replay["labels"]) == {"a@r1", "b@r0"} and replay["events"] and replay["frames"] == []


def test_live_tables_put_the_live_seat_in_each_seat_against_the_baselines():
    game = Toy(seats=3)
    entrants = [entrant("x@live", kind="live")] + referee.baseline_entrants(game)
    tables = referee.live_tables(game, entrants, [5, 6, 7])
    assert [seed for seed, _ in tables] == [5, 6, 7]
    assert [order.index(0) for _, order in tables] == [0, 2, 1]
    assert all(sorted(order) == [0, 1, 2] for _, order in tables)


# --- every real game, once -----------------------------------------------------------------------


@pytest.mark.parametrize("name", games.names())
def test_every_registered_game_plays_end_to_end_with_baselines_and_a_written_bot(name, tmp_path):
    try:
        game = games.get(name)
    except ImportError:
        pytest.skip(f"{name} cannot be imported here")
    bot = write_bot(tmp_path, "import random\ndef choose(view):\n    return random.randrange(len(view['legal']))\n")
    entrants = referee.baseline_entrants(game) + [referee.Entrant(
        "x@r0", BOT, lambda: BotPlayer("x@r0", bot, lane="x", round_number=0, move_ms=SLOW, load_ms=SLOW),
        lane="x", round=0)]
    mine = len(entrants) - 1
    plan = referee.schedule(game.seats, referee.padded(game, list(entrants)), [11])
    tables = [item for item in plan if mine in item[1]][:2]
    summary = referee.tournament(game, entrants, [11], state_dir=tmp_path, clock=clock, analyze_every=1, tables=tables)
    rows, _ = ledger.read(store.matches_path(tmp_path))
    assert summary.matches == len(rows) == len(tables) >= 1
    for row in rows:
        assert len(row["seats"]) == game.seats and row["decisions"] > 0
        assert all(0.0 <= seat["score"] <= 1.0 for seat in row["seats"])
        mine = next(seat for seat in row["seats"] if seat["label"] == "x@r0")
        assert not any(mine.get(key) for key in ("illegal", "timeouts", "crashes", "errors", "fallbacks"))
        assert mine["own"] == mine["decisions"] and len(json.dumps(row)) < 20000
    assert list(store.logs_dir(tmp_path, name, "x", 0).glob("match-*.json"))
