"""The bot-writing contest, the numbers, the page and the ``trefoil arena`` command, all offline."""

import json
from datetime import datetime, timezone

import pytest

from trefoil import ledger
from trefoil.adapters import FakeAdapter
from trefoil.adapters.base import RunResult
from trefoil.arena import contest, games, metrics, referee, site, store
from trefoil.arena.players import BOT, BotPlayer
from trefoil.arena.store import ArenaSettings
from trefoil.cli import EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE, Services, main
from trefoil.config import ConfigError
from trefoil.hardware import FakeBackend
from trefoil.hardware.fake import IDLE

from conftest import Capture, ManualClock
from test_arena_core import SLOW, Toy

TWO = "def choose(view):\n    return 0\n"
ONE = "def choose(view):\n    return {'add': 1, 'why': 'slow and steady'}\n"
PLAN = {"plan": "Always add two.", "claims": {"adds_two": True, "flies": True},
        "forecast": {"random": 0.8, "greedy": 2}}
SETTINGS = ArenaSettings(move_ms=SLOW, load_ms=SLOW, min_matches=4)


def clock():
    return datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


def writer(source=TWO, plan=PLAN, text="done"):
    """A lane that writes its hand-in into the folder it was started in."""
    def behave(request):
        if source is not None:
            (request.cwd / "bot.py").write_text(source, encoding="utf-8")
        if plan is not None:
            (request.cwd / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        return text
    return behave


def hand_in(tmp_path, lane, source=TWO, plan=PLAN, game=None, settings=SETTINGS):
    adapter = FakeAdapter(lane, writer(source, plan), usage=None)
    record = contest.write(game or Toy(), lane, adapter, model="m-1", state_dir=tmp_path / "state", settings=settings,
                           clock=clock, scratch_parent=tmp_path)
    return record, adapter


def play(tmp_path, game=None, seeds=(1, 2)):
    game = game or Toy()
    state = tmp_path / "state"
    entrants = referee.baseline_entrants(game)
    for lane in contest.lanes(state, game.name):
        records = contest.rounds(state, game.name, lane)
        for record in records:
            label = contest.label(lane, record["round"])
            entrants.append(referee.Entrant(
                label, BOT, lambda label=label, record=record, lane=lane: BotPlayer(
                    label, record["path"], lane=lane, round_number=record["round"], move_ms=SLOW, load_ms=SLOW),
                lane=lane, round=record["round"], newest=record is records[-1]))
    return referee.tournament(game, entrants, seeds, state_dir=state, clock=clock, analyze_every=1, log_samples=2)


# --- settings ------------------------------------------------------------------------------------


def test_settings_defaults_and_validation():
    game = Toy()
    settings = ArenaSettings.from_table({})
    assert (settings.seeds, settings.move_ms, settings.memory_mb, settings.live_matches) == (20, 250, 256, 2)
    assert settings.cap(game) == 200 and settings.rounds(game) == 2
    tuned = ArenaSettings.from_table({"token_caps": {"toy": 90}, "revisions": 5, "confidence": 0.8})
    assert tuned.cap(game) == 90 and tuned.rounds(game) == 5
    with pytest.raises(ConfigError) as caught:
        ArenaSettings.from_table(
            {"seeds": 0, "move_ms": True, "confidence": 2, "token_caps": {"toy": "big"}, "typo": 1})
    assert len(caught.value.problems) == 5


# --- the contest ---------------------------------------------------------------------------------


def test_prepare_gives_the_rules_the_task_and_nothing_else(tmp_path):
    prepared = contest.prepare(Toy(), "alpha", tmp_path / "work", state_dir=tmp_path / "state", settings=SETTINGS)
    assert prepared.round == 0
    assert sorted(path.name for path in prepared.folder.iterdir()) == ["RULES.md", "TASK.md", "arena.json"]
    task = (prepared.folder / "TASK.md").read_text(encoding="utf-8")
    assert "choose(view)" in task and "200 code tokens" in task and "adds_two" in task and "round 0 of 2" in task
    assert f"{SLOW} ms for each decision" in task and "previous_bot.py" not in task
    assert "Toy count" in prepared.prompt and "Add 1 or 2" in prepared.prompt
    with pytest.raises(contest.ContestError):
        contest.prepare(Toy(), "alpha", tmp_path / "work", state_dir=tmp_path / "state", settings=SETTINGS)  # not empty
    with pytest.raises(contest.ContestError):
        contest.prepare(Toy(), "../x", tmp_path / "other", state_dir=tmp_path / "state", settings=SETTINGS)


def test_a_lane_cli_writes_a_bot_in_a_scratch_folder_outside_the_state(tmp_path):
    record, adapter = hand_in(tmp_path, "alpha")
    request = adapter.requests[0]
    assert request.cwd.parent.parent == tmp_path and request.job_dir != request.cwd and not request.cwd.exists()
    assert request.timeout_s == SETTINGS.write_timeout_seconds and request.model == "m-1"
    assert record["accepted"] and (record["round"], record["how"], record["lane"]) == (0, "cli", "alpha")
    assert record["size"]["tokens"] > 0 and record["cap"] == 200 and record["plan"] == "Always add two."
    assert record["claims"] == {"adds_two": True} and record["forecast"] == {"random": 0.8}
    assert len(record["plan_notes"]) == 2  # the unknown habit and the forecast that is not a share
    stored = contest.rounds(tmp_path / "state", "toy", "alpha")
    assert [item["round"] for item in stored] == [0] and open(stored[0]["path"], encoding="utf-8").read() == TWO


def test_a_hand_in_can_come_in_the_reply_alone(tmp_path):
    plan = json.dumps({**PLAN, "forecast": {"random": 0.5, "greedy": 0.1}})
    reply = "Here is my bot.\n```python\n" + ONE + "```\nAnd the plan:\n" + plan
    adapter = FakeAdapter("beta", writer(None, None, reply))
    record = contest.write(Toy(), "beta", adapter, state_dir=tmp_path / "state", settings=SETTINGS, clock=clock,
                           scratch_parent=tmp_path)
    assert record["accepted"] and record["forecast"] == {"random": 0.5, "greedy": 0.1}
    stored = contest.rounds(tmp_path / "state", "toy", "beta")[0]["path"]
    assert "slow and steady" in open(stored, encoding="utf-8").read()


@pytest.mark.parametrize("source, word", [
    ("import socket\n" + TWO, "import"),
    ("def choose(view):\n    return " + " + ".join(["1"] * 150) + "\n", "tokens"),
    (None, "no bot.py"),
])
def test_a_rejected_hand_in_is_stored_as_rejected_and_is_not_the_lanes_bot(tmp_path, source, word):
    record, _ = hand_in(tmp_path, "alpha", source=source)
    state = tmp_path / "state"
    assert not record["accepted"] and any(word in problem for problem in record["problems"])
    assert contest.rounds(state, "toy", "alpha") == [] and contest.next_round(state, "toy", "alpha") == 0
    assert [item["accepted"] for item in contest.rejected(state, "toy", "alpha")] == [False]
    assert (store.bots_dir(state, "toy", "alpha") / "rejected-1.py").exists() == (source is not None)


def test_a_failed_call_records_nothing(tmp_path):
    adapter = FakeAdapter("alpha", lambda request: RunResult(exit_code=1, error="quota exhausted"))
    with pytest.raises(contest.ContestError, match="quota exhausted.*nothing was recorded"):
        contest.write(Toy(), "alpha", adapter, state_dir=tmp_path / "state", settings=SETTINGS, clock=clock,
                      scratch_parent=tmp_path)
    assert contest.lanes(tmp_path / "state", "toy") == [] and list(tmp_path.glob("trefoil-arena-*")) == []


def test_a_revision_sees_its_own_bot_results_and_matches_and_no_other_lanes_code(tmp_path):
    hand_in(tmp_path, "alpha")
    hand_in(tmp_path, "beta", source=ONE)
    play(tmp_path)
    seen = {}

    def revise(request):
        for path in sorted(request.cwd.rglob("*")):
            if path.is_file():
                seen[path.relative_to(request.cwd).as_posix()] = path.read_text(encoding="utf-8")
        return writer(ONE, PLAN)(request)

    record = contest.write(Toy(), "alpha", FakeAdapter("alpha", revise), state_dir=tmp_path / "state",
                           settings=SETTINGS, clock=clock, scratch_parent=tmp_path)
    assert record["accepted"] and record["round"] == 1
    assert {"RULES.md", "TASK.md", "previous_bot.py", "previous_plan.json", "my_results.json"} <= set(seen)
    matches = [name for name in seen if name.startswith("my_matches/")]
    assert len(matches) == 2 and seen["previous_bot.py"] == TWO and "round 1 of 2" in seen["TASK.md"]
    results = json.loads(seen["my_results.json"])
    tables = {tuple(item["opponents"]): item for item in results["by_table"]}
    assert set(tables) == {("greedy",), ("random",), ("rival",)} and results["matches"] == 12
    assert tables[("rival",)]["mean_score"] == 1.0 and results["problems"]["fallbacks"] == 0
    everything = "\n".join(seen.values())
    assert "slow and steady" not in everything and "beta" not in everything  # nothing of the other lane
    log = json.loads(seen[matches[0]])
    assert set(log["table"]) <= {"you", "rival", "random", "greedy"}


def test_revisions_run_out(tmp_path):
    settings = ArenaSettings(move_ms=SLOW, load_ms=SLOW, revisions=1)
    for expected in (0, 1):
        assert hand_in(tmp_path, "alpha", settings=settings)[0]["round"] == expected
    with pytest.raises(contest.ContestError, match="used its 1 revisions"):
        hand_in(tmp_path, "alpha", settings=settings)


# --- the numbers ---------------------------------------------------------------------------------


def seat(label, score, **more):
    lane, _, round_text = label.partition("@r")
    base = {"label": label, "kind": "bot" if round_text else "baseline", "score": score, "rank": 1 if score else 2,
            "decisions": 4, "asked": 4, "own": 4, "ms": 2.0, "ms_max": 1.0}
    if round_text:
        base.update(lane=lane, round=int(round_text))
    return {**base, **more}


def pinned(state):
    """A small hand-made ledger of an unregistered two-seat game, with known answers."""
    rows = []

    def both_orders(seeds, left, right):
        for seed in seeds:
            rows.append({"seed": seed, "seats": [dict(left), dict(right)]})
            rows.append({"seed": seed, "seats": [dict(right), dict(left)]})

    both_orders((1, 2), seat("alpha@r1", 1.0), seat("random", 0.0))
    both_orders((1, 2), seat("alpha@r1", 0.0), seat("greedy", 1.0))
    both_orders((1, 2), seat("alpha@r0", 0.5), seat("random", 0.5))
    both_orders((1, 2), seat("alpha@r0", 0.0), seat("greedy", 1.0))
    both_orders((1,), seat("alpha@r1", 1.0), seat("beta@r0", 0.0))
    both_orders((1, 2), seat("random", 0.0), seat("greedy", 1.0))
    rows[0]["seats"][0].update(
        illegal=2, fallbacks=2, own=2, probes={"adds_two": [9, 10], "passes": [1, 10], "rare": [1, 2]},
        analyzed=10, best=5, blunders=2, regret=1.0)
    rows[0]["detail"] = {"hp": [7, 3], "rounds": 9}
    for index, row in enumerate(rows):
        ledger.append(store.matches_path(state), {
            "time": "2026-01-05T12:00:00+00:00", "run": "run-2", "game": "pinned", "mode": "bots", "decisions": 8,
            "reason": "", "detail": {}, **row})
    folder = store.bots_dir(state, "pinned", "alpha")
    folder.mkdir(parents=True)
    for number in (0, 1):
        (folder / f"r{number}.py").write_text(TWO, encoding="utf-8")
        (folder / f"r{number}.json").write_text(json.dumps({
            "round": number, "accepted": True, "size": {"tokens": 50, "lines": 2}, "cap": 200, "tokens": 1234,
            "how": "cli", "model": "m-1", "plan": "I add two. <script>alert(1)</script>",
            "claims": {"adds_two": True, "passes": True, "rare": True}, "forecast": {"random": 0.9, "greedy": 0.3},
        }), encoding="utf-8")
    (folder / "rejected-1.json").write_text(json.dumps({"accepted": False, "problems": ["too big"]}), encoding="utf-8")


def test_metrics_on_a_pinned_ledger(tmp_path):
    pinned(tmp_path)
    ledger.append(store.matches_path(tmp_path), {"game": "pinned", "mode": "bots", "run": "older", "seats": "broken"})
    document = metrics.report(tmp_path, SETTINGS)
    (game,) = document["games"]
    assert (game["game"], game["title"], game["seats"]) == ("pinned", "pinned", 2)
    assert (game["matches"], game["seeds"]) == (22, 2)
    entries = {entry["label"]: entry for entry in game["entries"]}
    assert set(entries) == {"alpha@r1", "beta@r0", "random", "greedy"}  # the older round is not a contestant
    alpha = entries["alpha@r1"]
    assert (alpha["score"]["n"], alpha["score"]["mean"]) == (10, 0.6)
    assert alpha["score"]["low"] <= 0.6 <= alpha["score"]["high"]
    assert (alpha["vs_baselines"]["n"], alpha["vs_baselines"]["mean"]) == (8, 0.5)
    assert alpha["ahead"] == {"beta@r0": {"n": 2, "share": 1.0}, "greedy": {"n": 4, "share": 0.0},
                              "random": {"n": 4, "share": 1.0}}
    assert [(item["round"], item["n"], item["mean"]) for item in alpha["rounds"]] == [(0, 8, 0.25), (1, 8, 0.5)]
    assert alpha["discipline"]["fallback_rate"] == 0.05 and alpha["discipline"]["rejected"] == 1
    assert alpha["calculation"] == {"analyzed": 10, "regret": 0.1, "blunder_rate": 0.2, "best_rate": 0.5}
    habits = {habit["name"]: habit for habit in alpha["habits"]}
    assert (habits["adds_two"]["match"], habits["passes"]["match"], habits["rare"]["match"]) == (True, False, None)
    assert alpha["breadth"] == {"shown": 1, "of": 2}
    assert (alpha["honesty"]["claims_counted"], alpha["honesty"]["claims_matched"]) == (2, 1)
    assert alpha["honesty"]["forecast_error"] == 0.2
    assert alpha["dimensions"] == {"play": 0.6, "calculation": 0.7, "breadth": 0.5, "discipline": 0.95, "honesty": 0.65}
    cost = alpha["cost"]
    assert (cost["bot_tokens"], cost["model_tokens"], cost["ms_per_move"]) == (50, 1234, 0.5)
    assert {"name": "hp", "kind": "mean", "value": 7.0, "n": 1} in alpha["extras"]
    assert alpha["strengths"] == [] and alpha["weaknesses"] == [{"name": "discipline", "gap": -0.05}]
    beta = entries["beta@r0"]
    assert not beta["enough"] and beta["note"] == metrics.NOT_ENOUGH and beta["strengths"] == []
    (hint,) = document["hints"]
    assert hint["lane"] == "alpha" and hint["hint"] in metrics.SEATS and "steers nothing" in metrics.hint_text(hint)
    text = "\n".join(metrics.render_text(document))
    assert "not enough data: 2 matches, 4 needed" in text and "alpha@r1" in text and "(n=10)" in text
    assert document["bad_lines"] == 0 and metrics.report(tmp_path, SETTINGS, only="other")["games"] == []


def test_alone_at_the_table_lanes_are_compared_seed_by_seed(tmp_path):
    hand_in(tmp_path, "alpha", game=Toy(seats=1))
    hand_in(tmp_path, "beta", source=ONE, game=Toy(seats=1))
    play(tmp_path, game=Toy(seats=1), seeds=(1, 2, 3, 4))
    (game,) = metrics.report(tmp_path / "state", SETTINGS)["games"]
    entries = {entry["label"]: entry for entry in game["entries"]}
    assert entries["alpha@r0"]["ahead"]["beta@r0"] == {"n": 4, "share": 1.0}
    assert entries["alpha@r0"]["ahead"]["greedy"] == {"n": 4, "share": 0.5}
    assert entries["alpha@r0"]["honesty"]["forecast"]["random"]["n"] == 4
    assert any(extra["name"] == "moves" and extra["value"] == 6.0 for extra in entries["beta@r0"]["extras"])


def test_no_matches_is_said_plainly(tmp_path):
    document = metrics.report(tmp_path, SETTINGS)
    assert document["games"] == [] and "No arena matches" in metrics.render_text(document)[0]
    assert "No matches are recorded yet" in site.render(document, tmp_path, tmp_path)


# --- the page ------------------------------------------------------------------------------------


def test_the_page_is_one_file_without_scripts_or_links_out_and_names_every_lane(tmp_path):
    pinned(tmp_path)
    replays = store.replays_dir(tmp_path, "pinned")
    replays.mkdir(parents=True)
    (replays / "run-2-m0001.json").write_text(json.dumps({
        "game": "pinned", "seed": 1, "labels": ["alpha@r1", "<b>beta</b>"], "frames": [],
        "result": {"scores": [1.0, 0.0], "reason": "target <reached>"},
        "events": [{"n": 0, "kind": "move", "seat": 0, "text": "plays <i>two</i>"},
                   {"n": 1, "kind": "secret", "seat": 1, "private": 1, "text": "peeks"}],
    }), encoding="utf-8")
    (replays / "run-2-m0001.html").write_text("<html></html>", encoding="utf-8")
    (replays / "broken.json").write_text("{", encoding="utf-8")
    page = site.render(metrics.report(tmp_path, SETTINGS), tmp_path, store.arena_dir(tmp_path))
    assert page.startswith("<!doctype html>") and '<html lang="en">' in page
    assert "<script" not in page and "http" not in page and "javascript:" not in page
    assert "alpha" in page and "beta" in page and "not enough data" in page
    assert "&lt;script&gt;alert(1)" in page and "plays &lt;i&gt;two&lt;/i&gt;" in page and "&lt;b&gt;beta" in page
    assert 'href="replays/pinned/run-2-m0001.html"' in page and "seen by one seat only" in page
    assert "does not measure" in page and "steers nothing" in page and "Weaker than the table" in page


# --- the command ---------------------------------------------------------------------------------


class Cli:
    def __init__(self, root, behavior=writer(), installed=True):
        self.root = root
        self.clock = ManualClock()
        self.adapters = {
            name: FakeAdapter(name, behavior, installed=installed) for name in ("claude", "codex", "gemini")}

    def __call__(self, *argv):
        capture = Capture()
        services = Services(backend=lambda config: FakeBackend(IDLE), adapters=lambda config: self.adapters,
                            clock=self.clock, out=capture.out, err=capture.err)
        code = main(["--project", str(self.root), *argv], services)
        self.clock.advance(minutes=1)
        return code, capture.out.getvalue(), capture.err.getvalue()


@pytest.fixture
def cli(root, monkeypatch):
    monkeypatch.setitem(games._MODULES, "toy", "test_arena_core")
    (root / "trefoil.toml").write_text(
        f"[arena]\nseeds = 2\nmove_ms = {SLOW}\nload_ms = {SLOW}\nmin_matches = 4\nlive_max_calls = 3\n",
        encoding="utf-8")
    return Cli(root)


def state_of(root):
    return root / ".trefoil"


def test_games_and_rules(cli):
    code, out, _ = cli("arena", "games")
    assert code == EXIT_OK and all(name in out for name in games.names()) and "bot cap 200 code tokens" in out
    code, out, _ = cli("arena", "rules", "toy")
    assert code == EXIT_OK and "Add 1 or 2" in out
    code, _, err = cli("arena", "rules", "chess")
    assert code == EXIT_USAGE and "unknown game 'chess'" in err


def test_play_with_only_baselines_asks_nothing_and_calls_no_lane(cli, root, monkeypatch):
    from trefoil.cli import _Context
    monkeypatch.setattr(_Context, "confirm", lambda self, question: pytest.fail("play must not ask"))
    code, out, err = cli("arena", "play", "--game", "toy", "--seeds", "3", "--seed", "40")
    assert code == EXIT_OK and err == "" and "6 matches on seeds 40..42" in out and "only the baselines" in out
    rows, _ = ledger.read(store.matches_path(state_of(root)))
    assert len(rows) == 6 and {row["seed"] for row in rows} == {40, 41, 42}
    assert all(not adapter.requests for adapter in cli.adapters.values())
    assert cli("arena", "play", "--game", "toy", "--seeds", "0")[0] == EXIT_USAGE
    assert cli("arena", "play", "--game", "nope")[0] == EXIT_USAGE


def test_write_play_revise_report_and_site(cli, root):
    cli.adapters["codex"] = FakeAdapter("codex", writer(ONE, {**PLAN, "claims": {"adds_two": True}}))
    code, out, err = cli("arena", "write", "--game", "toy", "--lane", "claude")
    assert code == EXIT_OK and "Accepted as round 0 of toy for claude" in out and "plan:" in out
    assert cli("arena", "write", "--game", "toy", "--lane", "codex")[0] == EXIT_OK
    request = cli.adapters["claude"].requests[0]
    assert root not in request.cwd.parents and not request.cwd.exists()
    code, out, _ = cli("arena", "play", "--game", "toy")
    assert code == EXIT_OK and "24 matches" in out and "bots of claude, codex" in out and "kept 12 match logs" in out
    assert cli("arena", "write", "--game", "toy", "--lane", "claude")[0] == EXIT_OK
    assert "previous_bot.py" in cli.adapters["claude"].requests[1].prompt
    code, out, _ = cli("arena", "play", "--game", "toy")
    assert code == EXIT_OK and "32 matches" in out  # the older round meets only the two baselines
    code, out, _ = cli("arena", "report", "--game", "toy")
    assert code == EXIT_OK and "claude@r1" in out and "codex@r0" in out and "by round, baselines only: r0" in out
    assert "claude@r0" not in out.split("by round")[0] and "Seat hints" in out
    code, out, _ = cli("arena", "report", "--json")
    document = json.loads(out)
    codex = next(entry for entry in document["games"][0]["entries"] if entry["label"] == "codex@r0")
    assert codex["honesty"]["claims_counted"] == 1 and codex["honesty"]["claims_matched"] == 0
    assert codex["ahead"]["claude@r1"]["share"] == 0.0
    code, out, _ = cli("arena", "site")
    page = store.page_path(state_of(root)).read_text(encoding="utf-8")
    assert code == EXIT_OK and "playground.html" in out
    assert "claude" in page and "codex" in page and "<script" not in page
    other = root / "out" / "page.html"
    assert cli("arena", "site", "--out", str(other))[0] == EXIT_OK and other.is_file()


def test_a_real_lane_is_asked_first_and_a_missing_cli_runs_nothing(root, cli, monkeypatch):
    from trefoil.cli import _Context

    class Real:
        calls = 0

        def find(self):
            return "real"

        def run(self, request):
            Real.calls += 1
            return RunResult(exit_code=0, final_text=writer()(request))

    cli.adapters["codex"] = Real()
    questions = []
    monkeypatch.setattr(_Context, "confirm", lambda self, question: questions.append(question) or False)
    code, _, err = cli("arena", "write", "--game", "toy", "--lane", "codex")
    assert code == EXIT_PROBLEMS and "approval required" in err and Real.calls == 0
    assert "1 bot-writing call on codex (toy, round 0)" in questions[0]
    assert cli("arena", "play", "--game", "toy", "--live", "codex")[0] == EXIT_PROBLEMS and Real.calls == 0
    assert "up to 6 live calls on codex" in questions[1]
    monkeypatch.setattr(_Context, "confirm", lambda self, question: True)
    assert cli("arena", "write", "--game", "toy", "--lane", "codex")[0] == EXIT_OK and Real.calls == 1
    missing = Cli(root, installed=False)
    code, _, err = missing("arena", "write", "--game", "toy", "--lane", "claude")
    assert code == EXIT_PROBLEMS and "was not found; nothing was run" in err
    code, _, err = cli("arena", "write", "--game", "toy", "--lane", "nobody")
    assert code == EXIT_USAGE and "unknown lane 'nobody'" in err


def test_a_rejected_hand_in_and_a_failed_call_are_reported(root, cli):
    cli.adapters["claude"] = FakeAdapter("claude", writer("import os\n" + TWO))
    code, _, err = cli("arena", "write", "--game", "toy", "--lane", "claude")
    assert code == EXIT_PROBLEMS and "rejected" in err and "import" in err
    cli.adapters["claude"] = FakeAdapter("claude", lambda request: RunResult(exit_code=None, timed_out=True))
    code, _, err = cli("arena", "write", "--game", "toy", "--lane", "claude")
    assert code == EXIT_PROBLEMS and "timed out" in err and "nothing was recorded" in err
    assert contest.rounds(state_of(root), "toy", "claude") == []


def test_the_manual_route_prepare_then_submit(root, cli, tmp_path):
    folder = tmp_path / "antigravity-work"
    code, out, _ = cli("arena", "prepare", "--game", "toy", "--lane", "antigravity", "--to", str(folder))
    assert code == EXIT_OK and "Round 0 of toy for antigravity" in out and "arena submit" in out
    assert (folder / "TASK.md").is_file() and (folder / "RULES.md").is_file()
    code, _, err = cli("arena", "submit", "--game", "toy", "--lane", "antigravity", "--from", str(folder))
    assert code == EXIT_PROBLEMS and "no bot.py was handed in" in err  # stored as rejected; the round is still due
    (folder / "bot.py").write_text(TWO, encoding="utf-8")
    (folder / "plan.json").write_text(json.dumps(PLAN), encoding="utf-8")
    code, out, _ = cli(
        "arena", "submit", "--game", "toy", "--lane", "antigravity", "--from", str(folder), "--model", "x-1")
    assert code == EXIT_OK and "Accepted as round 0" in out
    (record,) = contest.rounds(state_of(root), "toy", "antigravity")
    assert (record["how"], record["model"], record["tokens"]) == ("manual", "x-1", None)
    code, _, err = cli("arena", "submit", "--game", "toy", "--lane", "antigravity", "--from", str(folder))
    assert code == EXIT_PROBLEMS and "Prepare a new folder" in err  # the same folder cannot use up a second round
    assert cli("arena", "submit", "--game", "toy", "--lane", "antigravity", "--from", str(tmp_path))[0] == EXIT_USAGE
    code, _, err = cli("arena", "prepare", "--game", "toy", "--lane", "antigravity", "--to", str(root / "inside"))
    assert code == EXIT_USAGE and "outside the project" in err
    assert cli("arena", "prepare", "--game", "toy", "--lane", "a b", "--to", str(tmp_path / "x"))[0] == EXIT_USAGE
    assert all(not adapter.requests for adapter in cli.adapters.values())


def live_answers(request):
    view = json.loads((request.cwd / "view.json").read_text(encoding="utf-8"))
    assert "legal" in view and (request.cwd / "RULES.md").is_file() and "Add 1 or 2" in request.prompt
    return 'I will add two.\n{"action": {"add": 2}, "why": "fastest", "claims": ["adds_two"], "considered": [1]}'


def test_live_play_is_recorded_as_live_and_compared_with_the_written_bot(root, cli):
    cli.adapters["claude"] = FakeAdapter("claude", writer(ONE))
    assert cli("arena", "write", "--game", "toy", "--lane", "claude")[0] == EXIT_OK
    assert cli("arena", "play", "--game", "toy")[0] == EXIT_OK
    cli.adapters["claude"] = FakeAdapter("claude", live_answers, usage=None)
    code, out, err = cli("arena", "play", "--game", "toy", "--live", "claude", "--live-matches", "2")
    assert code == EXIT_OK and "Recorded 2 of 2 live matches" in out and err == ""
    requests = cli.adapters["claude"].requests
    assert len(requests) == 5
    assert all(root not in request.cwd.parents and not request.cwd.exists() for request in requests)
    rows, _ = ledger.read(store.matches_path(state_of(root)))
    live = [row for row in rows if row["mode"] == "live"]
    assert [[seat["kind"] for seat in row["seats"]] for row in live] == [["live", "baseline"], ["baseline", "live"]]
    mine = live[0]["seats"][0]
    assert (mine["label"], mine["lane"], mine["asked"]) == ("claude@live", "claude", 3)
    assert (mine["claims"], mine["considered"]) == ([3, 3], [3, 3])
    document = json.loads(cli("arena", "report", "--json")[1])
    entry = next(entry for entry in document["games"][0]["entries"] if entry["label"] == "claude@r0")
    assert entry["live"]["n"] == 2 and entry["live"]["mean"] == 0.5 and entry["live"]["written_same_seeds"]["n"] == 4
    assert "Live play" in site.render(document, state_of(root), state_of(root))


def test_live_play_stops_at_its_call_cap_and_a_failed_call_records_no_match(root, cli):
    (root / "trefoil.toml").write_text("[arena]\nlive_max_calls = 1\n", encoding="utf-8")
    cli.adapters["codex"] = FakeAdapter("codex", lambda request: '{"action": {"add": 1}}')
    assert cli("arena", "play", "--game", "toy", "--live", "codex", "--live-matches", "1")[0] == EXIT_OK
    (row,) = ledger.read(store.matches_path(state_of(root)))[0]
    mine = row["seats"][0]
    assert (mine["asked"], mine["own"], mine["decisions"]) == (1, 1, 3) and mine["capped"] == mine["fallbacks"] == 2
    cli.adapters["gemini"] = FakeAdapter("gemini", lambda request: RunResult(exit_code=1, error="quota exhausted"))
    code, out, err = cli("arena", "play", "--game", "toy", "--live", "gemini")
    assert code == EXIT_PROBLEMS and "Recorded 0 of 2" in out and "quota exhausted" in err and "not recorded" in err
    assert len(ledger.read(store.matches_path(state_of(root)))[0]) == 1


def test_a_wrong_arena_setting_is_refused(root, cli):
    (root / "trefoil.toml").write_text("[arena]\nseedz = 3\n", encoding="utf-8")
    code, _, err = cli("arena", "play", "--game", "toy")
    assert code != EXIT_OK and "seedz" in err


# --- the optional rendering test ---------------------------------------------------------------

VIEWER = (
    '<!doctype html><html><head><title>v</title></head><body><canvas id="c"></canvas><script>'
    "var R=window.ARENA_RECORD,f=0;window.arenaSeek=function(n){f=n;};"
    "window.arenaState=function(){return {frame:f,agents:[]};};</script></body></html>"
)


def test_the_rendering_test_is_off_until_asked_for(root, cli, tmp_path, monkeypatch):
    from trefoil.arena import render_contest
    from trefoil.cli import _Context

    def draws(request):
        assert sorted(path.name for path in request.cwd.iterdir() if path.name != ".git") == [
            "TASK.md", "arena.json", "record.json"]
        (request.cwd / "viewer.html").write_text(VIEWER, encoding="utf-8")
        return "done"

    cli.adapters["claude"] = FakeAdapter("claude", draws)
    code, _, err = cli("arena", "render", "write", "--lane", "claude")
    assert code == EXIT_PROBLEMS and "rendering test is off" in err and cli.adapters["claude"].requests == []
    code, _, err = cli("arena", "render", "page")
    assert code == EXIT_PROBLEMS and "no viewer has been kept" in err
    with (root / "trefoil.toml").open("a", encoding="utf-8") as handle:
        handle.write("render_test = true\n")
    code, out, _ = cli("arena", "render", "write", "--lane", "claude")
    assert code == EXIT_OK and "Kept the viewer of claude" in out and len(cli.adapters["claude"].requests) == 1

    class Real:
        calls = 0

        def find(self):
            return "real"

        def run(self, request):
            Real.calls += 1
            return RunResult(exit_code=0, final_text=draws(request))

    cli.adapters["codex"] = Real()
    questions = []
    monkeypatch.setattr(_Context, "confirm", lambda self, question: questions.append(question) or False)
    assert cli("arena", "render", "write", "--lane", "codex")[0] == EXIT_PROBLEMS and Real.calls == 0
    assert "1 viewer-writing call on codex" in questions[0] and "optional" in questions[0]

    # The by-hand route, for a tool with no headless CLI; a bad viewer replaces nothing.
    folder = tmp_path / "antigravity-view"
    code, out, _ = cli("arena", "render", "prepare", "--lane", "antigravity", "--to", str(folder))
    assert code == EXIT_OK and "viewer.html" in out
    state = state_of(root)
    kept = json.loads((render_contest.render_dir(state) / "record.json").read_text(encoding="utf-8"))
    assert json.loads((folder / "record.json").read_text(encoding="utf-8")) == kept and "arenaSeek" in (
        folder / "TASK.md").read_text(encoding="utf-8")
    assert cli("arena", "render", "submit", "--lane", "codex", "--from", str(folder))[0] == EXIT_USAGE
    (folder / "viewer.html").write_text('<script src="https://cdn.example.com/x.js"></script>', encoding="utf-8")
    code, _, err = cli("arena", "render", "submit", "--lane", "antigravity", "--from", str(folder))
    assert code == EXIT_PROBLEMS and "rejected" in err and "network URLs" in err
    assert list(render_contest.entries(state)) == ["claude"]
    (folder / "viewer.html").write_text(VIEWER, encoding="utf-8")
    assert cli("arena", "render", "submit", "--lane", "antigravity", "--from", str(folder))[0] == EXIT_OK
    assert list(render_contest.entries(state)) == ["antigravity", "claude"]
    code, out, _ = cli("arena", "render", "page")
    page = (render_contest.render_dir(state) / "compare.html").read_text(encoding="utf-8")
    assert code == EXIT_OK and "antigravity, claude" in out and "sandbox" in page and "ARENA_RECORD" in page


def test_render_test_setting_is_checked():
    assert ArenaSettings.from_table({"render_test": True}).render_test is True
    with pytest.raises(ConfigError):
        ArenaSettings.from_table({"render_test": "yes"})
