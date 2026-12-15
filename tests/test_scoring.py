"""Scores and points (REQUIREMENTS "v1.2 owner requirements" 3, CREW.md section 3): evidence
in, scores out, and nothing shown that production did not measure."""

import json
import os
from datetime import timedelta

import pytest

from trefoil import channel, crewhooks, reclaim, scoring
from trefoil.cli import EXIT_OK, EXIT_USAGE
from trefoil.config import ConfigError, load_config

from test_cli_gov import CONFIG, Cli
from test_wiring import TIME_BOX, LoggingPueue, task_folder, wired, write_config


def ev(clock, lane, dimension, value, weight=1.0, model="", days_ago=0, **more):
    return scoring.Evidence(clock() - timedelta(days=days_ago), lane, dimension, value, weight, model=model, **more)


# -- the algorithm ---------------------------------------------------------------------------------


def test_no_evidence_means_no_score_and_too_little_means_not_enough_data(clock):
    assert scoring.compute([], clock()).subjects == ()
    board = scoring.compute([ev(clock, "codex", "correctness", 1.0), ev(clock, "codex", "correctness", 1.0)], clock())
    [subject] = board.subjects
    assert subject.overall is None  # two observations are below min_samples = 3
    assert subject.dimension("correctness").enough is False and subject.samples == 2
    assert "not enough data" in scoring.render_text(board)


def test_a_score_is_pulled_toward_the_crew_average_until_evidence_builds_up(clock):
    crew = [ev(clock, "claude", "correctness", value) for value in (1, 1, 0, 1, 0, 1, 1, 0)]  # crew average near 0.6
    few = scoring.compute([*crew, *[ev(clock, "codex", "correctness", 1.0) for _ in range(3)]], clock())
    many = scoring.compute([*crew, *[ev(clock, "codex", "correctness", 1.0) for _ in range(60)]], clock())
    low, high = few.get("codex").dimension("correctness"), many.get("codex").dimension("correctness")
    assert low.raw == 100 and high.raw == 100  # the subject's own average is perfect both times
    assert low.crew < low.score < 90  # three perfect runs are not yet a 100
    assert high.score > 97 and high.confidence > low.confidence


def test_old_evidence_fades_so_a_model_is_scored_on_what_it_does_now(clock):
    past = [ev(clock, "codex", "correctness", 0.0, days_ago=120) for _ in range(10)]
    recent = [ev(clock, "codex", "correctness", 1.0, days_ago=1) for _ in range(5)]
    score = scoring.compute([*past, *recent], clock()).get("codex").dimension("correctness")
    assert score.raw > 85  # ten old failures weigh less than five fresh successes
    slow = scoring.compute([*past, *recent], clock(), scoring.ScoreSettings(half_life_days=3650))
    assert slow.get("codex").dimension("correctness").raw < 40


def test_each_model_generation_is_scored_on_its_own(clock):
    old = [ev(clock, "codex", "correctness", 0.0, model="gen-4") for _ in range(4)]
    new = [ev(clock, "codex", "correctness", 1.0, model="gen-5") for _ in range(4)]
    board = scoring.compute([*old, *new], clock())
    assert [entry.subject for entry in board.subjects] == ["codex/gen-5", "codex/gen-4"]
    assert board.get("codex/gen-5").overall > board.get("codex/gen-4").overall
    assert (board.get("codex/gen-5").lane, board.get("codex/gen-5").model) == ("codex", "gen-5")


def test_the_overall_score_uses_only_dimensions_with_enough_data_and_the_owners_weights(clock):
    evidence = [*[ev(clock, "codex", "backend", 1.0) for _ in range(5)],
                *[ev(clock, "codex", "frontend", 0.0) for _ in range(5)],
                ev(clock, "codex", "creativity", 0.0)]  # one observation: shown, not counted
    even = scoring.compute(evidence, clock()).get("codex")
    assert 45 < even.overall < 55
    weighted = scoring.compute(evidence, clock(), scoring.ScoreSettings(weights={"backend": 5.0, "frontend": 1.0}))
    assert weighted.get("codex").overall > 75
    assert [item.dimension for item in weighted.get("codex").dimensions][0] == "backend"  # heaviest first


def test_a_dimension_nobody_listed_is_still_a_dimension(clock):
    board = scoring.compute([ev(clock, "local", "translation", 0.8) for _ in range(3)], clock())
    assert board.get("local").dimension("translation").enough
    assert "Translation: " in scoring.render_text(board)


def test_points_are_earned_against_the_crew_average(clock):
    evidence = [*[ev(clock, "codex", "correctness", 1.0) for _ in range(4)],
                *[ev(clock, "claude", "correctness", 0.0) for _ in range(4)]]
    board = scoring.compute(evidence, clock())
    assert (board.get("codex").points, board.get("claude").points) == (20, -20)  # 4 x (1 - 0.5) x 10 each way
    alone = scoring.compute([ev(clock, "codex", "creativity", 0.9, weight=3.0)], clock())
    assert alone.get("codex").points == 12  # with nobody to compare with, against the midpoint


# -- tokens ----------------------------------------------------------------------------------------


def use(clock, lane, tokens, good=True, category="backend", task=""):
    return scoring.Usage(clock(), lane, tokens, category=category, good=good, task=task)


def test_token_cost_is_relative_to_the_same_kind_of_task_in_this_project(clock):
    usages = [use(clock, "codex", 10_000), use(clock, "claude", 20_000), use(clock, "local", 40_000),
              use(clock, "codex", 500_000, category="research"), use(clock, "claude", 520_000, category="research")]
    cost = {(item.lane, item.category): item for item in scoring.usage_evidence(usages) if item.dimension == "token_cost"}
    assert cost[("claude", "backend")].value == pytest.approx(0.5)  # the median backend task
    assert cost[("codex", "backend")].value == pytest.approx(2 / 3) and cost[("local", "backend")].value == pytest.approx(1 / 3)
    assert "0.50x the median backend task" in cost[("codex", "backend")].why
    # two research tasks are too few to form their own median: they are compared with every task
    assert cost[("codex", "research")].value < 0.1 and "the median task" in cost[("codex", "research")].why
    assert scoring.usage_evidence(usages[:1]) == []  # one usage has nothing to be compared with


def test_token_conversion_counts_tokens_that_went_into_kept_work(clock):
    usages = [use(clock, "codex", 10_000, good=True), use(clock, "codex", 10_000, good=True),
              use(clock, "codex", 40_000, good=False), use(clock, "claude", 10_000, good=None)]
    found = [item for item in scoring.usage_evidence(usages) if item.dimension == "token_conversion"]
    assert [(item.lane, item.value, item.weight) for item in found] == [("codex", 1.0, 1.0), ("codex", 1.0, 1.0),
                                                                        ("codex", 0.0, 4.0)]
    board = scoring.compute(found, clock(), scoring.ScoreSettings(prior_strength=0))
    assert board.get("codex").dimension("token_conversion").raw == pytest.approx(100 * 2 / 6)  # the costly failure weighs 4


def test_usage_is_read_from_the_task_folder_only_in_the_documented_shape(tmp_path):
    (tmp_path / scoring.USAGE_FILE).write_text(json.dumps({"tokens_in": 900, "tokens_out": 100, "model": "gen-5"}), "utf-8")
    assert scoring.usage_from_folder(tmp_path) == (1000, "gen-5")
    (tmp_path / scoring.USAGE_FILE).write_text(json.dumps({"tokens": 250}), "utf-8")
    assert scoring.usage_from_folder(tmp_path) == (250, "")
    for bad in ('{"tokens": "many"}', '{"tokens_in": -5, "tokens_out": 1}', "[1, 2]", "not json", '{"tokens": 0}'):
        (tmp_path / scoring.USAGE_FILE).write_text(bad, "utf-8")
        assert scoring.usage_from_folder(tmp_path) is None


# -- the ledger and the settings -------------------------------------------------------------------


@pytest.fixture
def config(root):
    (root / "trefoil.toml").write_text(CONFIG, encoding="utf-8")
    return load_config(root)


def test_evidence_needs_a_reason_and_is_read_back(config, clock):
    with pytest.raises(scoring.ScoreError) as error:
        scoring.record(config.state_dir, at=clock(), lane="codex", dimension="honesty", value=1.4, why="")
    assert "0 to 1" in str(error.value) and "reason" in str(error.value)
    scoring.record(config.state_dir, at=clock(), lane="codex", dimension="Honesty", value=1.0, why="said blocked, was blocked")
    scoring.record_usage(config.state_dir, at=clock(), lane="codex", tokens=1200, good=True)
    with (config.state_dir / scoring.EVENTS_FILE).open("a", encoding="utf-8") as handle:
        handle.write('{"event": "evidence", "at": "2026-01-05T12:00:00+00:00", "lane": "x", "dimension": "d", "value": 7}\n')
    evidence, usages, bad = scoring.load(config.state_dir)
    assert [(item.dimension, item.why) for item in evidence] == [("honesty", "said blocked, was blocked")]
    assert [(item.tokens, item.good) for item in usages] == [(1200, True)] and bad == 1


def test_scoring_settings_add_dimensions_weights_and_category_words(root):
    (root / "trefoil.toml").write_text(CONFIG + """
[scoring]
half_life_days = 14
min_samples = 2

[scoring.dimensions]
translation = { label = "Translation", weight = 2.0 }
honesty = 3

[scoring.categories]
translation = ["i18n", "localisation"]

[scoring.seats]
reviewer = "review_accuracy"
""", encoding="utf-8")
    settings = scoring.load_settings(load_config(root))
    assert (settings.half_life_days, settings.min_samples) == (14.0, 2)
    assert (settings.weight("translation"), settings.weight("honesty"), settings.weight("backend")) == (2.0, 3.0, 1.0)
    assert settings.dimension_for("I18N") == "translation" and settings.dimension_for("api") == "backend"
    assert settings.dimension_for("", tags=["ui"]) == "frontend" and settings.dimension_for("misc") == ""
    assert settings.dimension_for("api", seat="commander") == "commanding"  # the seat decides first
    assert settings.dimension_for("", seat="reviewer") == "review_accuracy"

    (root / "trefoil.toml").write_text(CONFIG + '\n[scoring]\nmin_samples = 0\nspeed = 1\n', encoding="utf-8")
    with pytest.raises(ConfigError) as error:
        scoring.load_settings(load_config(root))
    assert "min_samples" in " ".join(error.value.problems) and "unknown key: speed" in " ".join(error.value.problems)


def test_the_owners_verdict_on_a_version_counts_as_acceptance(config, clock, root):
    for name in ("v1", "v2"):
        (root / name).write_text("x", encoding="utf-8")
    reclaim.add_version(config.state_dir, root, "poster", ["v1"], at=clock(), lane="codex", model="gen-5")
    reclaim.add_version(config.state_dir, root, "poster", ["v2"], at=clock(), lane="claude")
    reclaim.set_verdict(config.state_dir, "poster", 1, "rejected", at=clock(), why="too dark")
    reclaim.set_verdict(config.state_dir, "poster", 2, "accepted", at=clock())
    evidence, _ = crewhooks.gather(config)
    assert sorted((item.subject, item.dimension, item.value, item.weight) for item in evidence) == [
        ("claude", "acceptance", 1.0, 3.0), ("codex/gen-5", "acceptance", 0.0, 3.0)]
    assert "the owner rejected poster v1 (too dark)" in [item.why for item in evidence]


# -- the commands ----------------------------------------------------------------------------------


@pytest.fixture
def cli(root):
    (root / "trefoil.toml").write_text(CONFIG, encoding="utf-8")
    return Cli(root)


def test_the_owner_rates_at_a_terminal_and_the_board_and_reasons_show_it(cli):
    code, out, err = cli("score", "rate", "creativity", "9", "--lane", "claude", "--why", "the pitch had a real idea")
    assert code == EXIT_USAGE and "interactive terminal" in err  # a script cannot speak as the owner
    cli.terminal = True
    for rating, why in (("9", "the pitch had a real idea"), ("8", "good naming"), ("10", "the mascot")):
        code, out, err = cli("score", "rate", "creativity", rating, "--lane", "claude", "--why", why)
        assert code == EXIT_OK
    assert cli("score", "rate", "creativity", "11", "--lane", "claude", "--why", "x")[0] == EXIT_USAGE

    code, out, err = cli("score", "board")
    assert "claude: " in out and "Creativity: " in out and "3 observed" in out
    code, out, err = cli("score", "board", "--json")
    [subject] = json.loads(out)["subjects"]
    assert subject["dimensions"][0]["dimension"] == "creativity" and subject["overall"] > 80
    code, out, err = cli("score", "why", "claude", "--dimension", "creativity")
    assert "the mascot" in out and "weight 3, owner" in out
    code, out, err = cli("score", "why", "nobody")
    assert "No evidence about nobody" in out


def test_usage_from_the_command_line_feeds_the_token_dimensions(cli):
    for lane, tokens, flag in (("codex", "10000", "--kept"), ("claude", "30000", "--not-kept"), ("codex", "12000", "--kept"),
                               ("codex", "9000", "--kept")):
        assert cli("score", "usage", "--lane", lane, "--tokens", tokens, flag)[0] == EXIT_OK
    assert cli("score", "usage", "--lane", "codex", "--tokens", "0")[0] == EXIT_USAGE
    code, out, err = cli("score", "board")
    assert "Token cost: " in out and "Token conversion: " in out
    code, out, err = cli("score", "why", "claude")
    assert "30000 tokens went into work that was not kept" in out


def test_the_phone_page_carries_the_scores(cli):
    cli.terminal = True
    for _ in range(3):
        cli("score", "rate", "companionship", "9", "--lane", "claude", "--why", "kind and <b>present</b>")
    code, out, err = cli("channel", "html", "-")
    assert "<h2>Scores</h2>" in out and "Companionship 9" in out and "<b>present</b>" not in out


# -- governed tasks --------------------------------------------------------------------------------


@pytest.fixture
def pueue(clock):
    return LoggingPueue(clock)


def brief(category):
    return f"---\ncategory: {category}\nmodel: gen-5\n---\nBuild the endpoint.\n{TIME_BOX}\n"


def run_one(root, clock, pueue, gov, task_id, name, *, fail=None, usage=None, say=None):
    folder = task_folder(root, name, brief("api"), "low", files=("RESULT.md",))
    pueue.add(task_id, "Running", folder=folder, started=clock(), root=root)
    gov.tick("run")
    if usage is not None:
        path = root / "work" / name / scoring.USAGE_FILE
        path.write_text(json.dumps({"tokens": usage}), encoding="utf-8")
        stamp = (clock() + timedelta(seconds=30)).timestamp()
        os.utime(path, (stamp, stamp))
    if say is not None:
        channel.post(load_config(root).state_dir, at=clock(), lane="codex", state=say, task=str(task_id), text="my word")
    clock.advance(minutes=1)
    if fail:
        pueue.logs[task_id] = fail
        pueue.finish(task_id, {"Failed": 1})
    else:
        pueue.finish(task_id)
    clock.advance(minutes=1)
    [outcome] = gov.tick("run").outcomes
    return outcome


def test_finished_governed_tasks_leave_evidence_with_reasons(root, clock, pueue):
    config = write_config(root)
    gov = wired(root, clock, pueue, config)
    first = run_one(root, clock, pueue, gov, 1, "a", usage=10_000, say="done")
    assert first.notes == ()  # the evidence goes to its own ledger, not into every outcome's notes
    run_one(root, clock, pueue, gov, 2, "b", usage=30_000, say="done", fail="Traceback: AssertionError in test_api\n")
    evidence, usages, bad = scoring.load(config.state_dir)
    assert bad == 0
    found = {(item.task, item.dimension): item for item in evidence}
    assert found[("1", "correctness")].value == 1.0 and found[("2", "correctness")].value == 0.0
    assert found[("1", "backend")].value == 1.0  # category "api" counts toward the backend dimension
    assert found[("1", "honesty")].value == 1.0 and found[("2", "honesty")].value == 0.0  # said done, failed
    assert "the lane said done, the governor recorded a failure" in found[("2", "honesty")].why
    assert all(item.model == "gen-5" and item.source == "governor" and item.why for item in evidence)
    assert [(item.task, item.tokens, item.good) for item in usages] == [("1", 10_000, True), ("2", 30_000, False)]
    board = crewhooks.score_board(config, clock(), scoring.ScoreSettings(min_samples=1))
    assert board.get("codex/gen-5").dimension("token_conversion") is not None


def test_a_quota_stop_is_not_evidence_about_the_work(root, clock, pueue):
    config = write_config(root)
    gov = wired(root, clock, pueue, config)
    outcome = run_one(root, clock, pueue, gov, 1, "a", fail="ERROR: You've hit your usage limit. Try again in 2 hours.\n")
    assert outcome.failure_class == "quota"
    evidence, usages, _ = scoring.load(config.state_dir)
    assert evidence == [] and usages == []
