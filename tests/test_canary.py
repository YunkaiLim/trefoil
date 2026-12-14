"""Canary tasks, confidence intervals and history. Everything is simulated locally with fixed seeds."""

import json

import pytest

from trefoil.canary import stats
from trefoil.canary.analyzer import CanarySettings, History, Sample, score_answer
from trefoil.canary.tasks import TASKS, AnswerError, get_task
from trefoil.config import ConfigError

GOOD = {
    "adaptive-opponent": {"base_effort": 0.3, "gain": 4, "key_round_effort": 0.95, "window": 20},
    "pity-curve": {"base_rate": 0.009, "soft_pity_start": 62, "ramp": 0.08, "hard_pity": 80},
    "rating-schedule": {"k_initial": 80, "k_final": 12, "settle_games": 30},
}
POOR = {
    "adaptive-opponent": {"base_effort": 1, "gain": 0, "key_round_effort": 1, "window": 1},
    "pity-curve": {"base_rate": 0.02, "soft_pity_start": 200, "ramp": 0, "hard_pity": 200},
    "rating-schedule": {"k_initial": 2, "k_final": 2, "settle_games": 1},
}


# -- tasks --------------------------------------------------------------------------


def test_there_are_three_tasks_with_prompts_that_list_every_answer_key():
    assert [task.id for task in TASKS] == ["adaptive-opponent", "pity-curve", "rating-schedule"]
    for task in TASKS:
        assert "Answer with one JSON object and nothing else." in task.prompt
        for field in task.fields:
            assert f'"{field.name}"' in task.prompt


@pytest.mark.parametrize("task_id", sorted(GOOD))
def test_scores_are_deterministic_bounded_and_separate_good_from_poor_answers(task_id):
    task = get_task(task_id)
    good, poor = task.score(GOOD[task_id]), task.score(POOR[task_id])
    assert task.score(GOOD[task_id]) == good  # same answer, same seed, same score
    assert 0.0 <= poor < good <= 1.0
    assert good - poor > 0.4
    assert task.score(GOOD[task_id], seed=7) != good  # another seed is another set of matches


def test_adaptive_opponent_must_play_key_rounds_seriously():
    task = get_task("adaptive-opponent")
    serious = task.score({"base_effort": 0.5, "gain": 5, "key_round_effort": 1, "window": 50})
    lazy = task.score({"base_effort": 0.5, "gain": 5, "key_round_effort": 0.3, "window": 50})
    assert serious > 0.9 and lazy < serious / 2


def test_parse_finds_the_answer_object_in_a_chatty_reply():
    task = get_task("rating-schedule")
    reply = 'Let me think {not json}. Earlier idea: {"k_initial": 1}\nFinal answer:\n```json\n{"k_initial": 80, "k_final": 12.5, "settle_games": 30}\n```'
    assert task.parse(reply) == {"k_initial": 80.0, "k_final": 12.5, "settle_games": 30}


@pytest.mark.parametrize(
    "reply, problem",
    [
        ("I would raise K early on.", "no JSON object"),
        ('{"k_initial": 80, "k_final": 12}', "'settle_games' must be a number"),
        ('{"k_initial": 80, "k_final": 12, "settle_games": 30, "extra": 1}', "unknown key 'extra'"),
        ('{"k_initial": 999, "k_final": 12, "settle_games": 30}', "'k_initial' must be from 1 to 200"),
        ('{"k_initial": 80, "k_final": 12, "settle_games": 30.5}', "'settle_games' must be a whole number"),
        ('{"k_initial": "80", "k_final": true, "settle_games": 30}', "'k_initial' must be a number"),
        ('{"k_initial": NaN, "k_final": 12, "settle_games": 30}', "'k_initial' must be from"),
    ],
)
def test_parse_rejects_answers_that_do_not_fit_the_task(reply, problem):
    with pytest.raises(AnswerError, match=problem):
        get_task("rating-schedule").parse(reply)


def test_an_answer_is_data_and_is_never_executed():
    sample = score_answer(get_task("pity-curve"), '{"base_rate": "__import__(\'os\').system(\'echo pwned\')"}')
    assert (sample.valid, sample.score) == (False, 0.0)
    assert "'base_rate' must be a number" in sample.note


def test_score_answer_keeps_the_parsed_answer_and_scores_invalid_replies_zero():
    task = get_task("pity-curve")
    good = score_answer(task, "Answer: " + json.dumps(GOOD["pity-curve"]))
    assert good.valid and good.score == task.score(GOOD["pity-curve"]) and json.loads(good.answer) == GOOD["pity-curve"]
    bad = score_answer(task, "no idea")
    assert (bad.valid, bad.score, bad.note) == (False, 0.0, "no JSON object in the answer")


# -- statistics ---------------------------------------------------------------------


def test_interval_contains_the_mean_and_narrows_with_more_samples():
    few = stats.mean_interval([0.2, 0.9, 0.4, 0.8])
    many = stats.mean_interval([0.2, 0.9, 0.4, 0.8] * 10)
    assert few.low <= few.mean <= few.high and many.low <= many.mean <= many.high
    assert few.mean == pytest.approx(many.mean)
    assert (many.high - many.low) < (few.high - few.low)
    assert stats.mean_interval([0.2, 0.9, 0.4, 0.8]) == few  # seeded bootstrap: same samples, same interval


def test_interval_for_identical_scores_is_a_point_and_for_one_sample_is_everything():
    assert stats.mean_interval([0.7] * 6) == stats.Interval(6, pytest.approx(0.7), pytest.approx(0.7), pytest.approx(0.7))
    assert stats.mean_interval([0.7]) == stats.Interval(1, 0.7, 0.0, 1.0)
    assert stats.mean_interval([]).n == 0
    assert stats.mean_interval([0.912, 0.9]).describe().endswith("(n=2)")


def test_a_higher_confidence_gives_a_wider_interval():
    scores = [0.1, 0.3, 0.5, 0.7, 0.9, 0.2, 0.8]
    narrow, wide = stats.mean_interval(scores, 0.80), stats.mean_interval(scores, 0.99)
    assert wide.low <= narrow.low and narrow.high <= wide.high and (wide.high - wide.low) > (narrow.high - narrow.low)


def test_compare_needs_separated_intervals_and_enough_samples_on_both_sides():
    high = stats.mean_interval([0.90, 0.92, 0.88, 0.95, 0.91])
    low = stats.mean_interval([0.50, 0.52, 0.48, 0.55, 0.51])
    noisy = stats.mean_interval([0.2, 0.95, 0.6, 0.9, 0.85])
    assert stats.compare(low, high, min_samples=5) == stats.REGRESSION
    assert stats.compare(high, low, min_samples=5) == stats.IMPROVEMENT
    assert stats.compare(noisy, high, min_samples=5) == stats.NO_CHANGE  # lower mean, but the intervals overlap
    assert stats.compare(low, high, min_samples=6) == stats.TOO_FEW
    assert stats.compare(stats.mean_interval([0.0]), high, min_samples=5) == stats.TOO_FEW  # one bad run proves nothing
    assert stats.compare(low, stats.mean_interval([]), min_samples=5) == stats.NO_HISTORY


# -- history ------------------------------------------------------------------------


def samples(*scores):
    return [Sample("{}", True, score) for score in scores]


@pytest.fixture
def history(config, clock):
    return History(config.db_path, clock=clock)


def test_runs_keep_model_settings_seed_scores_and_invalid_count(history):
    run_id = history.record("pity-curve", "fixture-model-1", "recorded", {"temperature": 0.7}, 42, [*samples(0.9, 0.8), Sample("nonsense", False, 0.0, "no JSON object in the answer")])
    (run,) = history.runs()
    assert run.id == run_id
    assert (run.task, run.model, run.source, run.settings, run.seed) == ("pity-curve", "fixture-model-1", "recorded", {"temperature": 0.7}, 42)
    assert run.scores == (0.9, 0.8, 0.0) and run.invalid == 1


def test_report_compares_the_latest_run_with_the_pooled_earlier_runs_of_the_same_model(history):
    settings = CanarySettings()
    history.record("pity-curve", "fixture-model-1", "recorded", {}, 1, samples(0.90, 0.92, 0.88, 0.95, 0.91))
    history.record("pity-curve", "fixture-model-2", "recorded", {}, 1, samples(0.10, 0.12, 0.08, 0.15, 0.11))  # another model: never mixed in
    (first, other) = history.report(settings)
    assert (first.model, first.verdict, first.baseline.n) == ("fixture-model-1", stats.NO_HISTORY, 0)
    history.record("pity-curve", "fixture-model-1", "recorded", {}, 1, samples(0.89, 0.93, 0.90, 0.94, 0.92))
    assert history.report(settings, model="fixture-model-1")[0].verdict == stats.NO_CHANGE
    history.record("pity-curve", "fixture-model-1", "recorded", {}, 1, samples(0.50, 0.52, 0.48, 0.55, 0.51))
    (line,) = history.report(settings, model="fixture-model-1")
    assert line.verdict == stats.REGRESSION
    assert (line.baseline.n, line.baseline_runs, line.current.n) == (10, 2, 5)
    assert line.current.high < line.baseline.low


def test_one_bad_run_is_never_called_a_regression(history):
    history.record("pity-curve", "fixture-model-1", "recorded", {}, 1, samples(0.90, 0.92, 0.88, 0.95, 0.91))
    history.record("pity-curve", "fixture-model-1", "recorded", {}, 1, samples(0.0))
    (line,) = history.report(CanarySettings())
    assert line.current.mean == 0.0 and line.verdict == stats.TOO_FEW


def test_runs_can_be_filtered_by_model_and_task(history):
    history.record("pity-curve", "fixture-model-1", "recorded", {}, 1, samples(0.9))
    history.record("rating-schedule", "fixture-model-1", "lane", {}, 1, samples(0.6))
    history.record("pity-curve", "fixture-model-2", "recorded", {}, 1, samples(0.8))
    assert [run.id for run in history.runs(model="fixture-model-1")] == [1, 2]
    assert [run.id for run in history.runs(task="pity-curve")] == [1, 3]


def test_canary_settings_are_validated():
    assert CanarySettings.from_table({"samples": 8, "confidence": 0.9}) == CanarySettings(samples=8, confidence=0.9)
    for table, problem in (
        ({"samples": 0}, "samples must be a whole number of at least 1"),
        ({"confidence": 1.5}, "confidence must be a number from 0.5 to below 1"),
        ({"nope": 1}, "unknown key 'nope'"),
    ):
        with pytest.raises(ConfigError) as caught:
            CanarySettings.from_table(table)
        assert any(problem in item for item in caught.value.problems)


def test_floor_and_effect_guard_against_tiny_deterministic_changes():
    for value in (0.971, 0.94):
        assert stats.compare(stats.mean_interval([value] * 5), stats.mean_interval([0.976] * 5), 5) == stats.NO_CHANGE
    assert stats.compare(stats.mean_interval([0.3] * 5), stats.mean_interval([0.9] * 5), 5) == stats.REGRESSION


def test_multi_seed_and_bonferroni():
    from dataclasses import replace
    seen = []
    task = replace(TASKS[0], simulate=lambda a, seed: seen.append(seed) or 0.5)
    task.score({}, 8)
    assert seen == [8, 9, 10] and stats.TASK_COUNT == len(TASKS)
