from datetime import datetime, timedelta, timezone

import pytest

from trefoil.effort import EffortError, EffortRules
from trefoil.planner import PlanJob, PlannerSettings, load_settings, plan, suggestions
from trefoil.power import PowerState
from trefoil.quota import QuotaState
from trefoil.scheduler import JobView

from conftest import make_config

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)

RULES = EffortRules.from_table({
    "task_types": {"translation": "low", "build": "high"},
    "ceilings": {"translation": "medium"},
    "keywords": [{"pattern": r"(?i)\barchitecture\b", "tier": "xhigh"}],
    "lanes": {
        "codex": {"efforts": ["low", "medium", "high", "xhigh"]},
        "gemini": {"max_effort": "high", "max_effort_until": "2026-01-10T00:00:00+00:00"},
    },
})

BRIEF = "Update the importer so that it accepts the new file layout and keeps the tests green."


def state(lane, used, budget=100.0, minutes_left=200.0):
    return QuotaState(lane, NOW - timedelta(minutes=300 - minutes_left), NOW + timedelta(minutes=minutes_left), budget, used, 30.0)


def job(id, lane="codex", **kwargs):
    kwargs.setdefault("brief", BRIEF)
    return PlanJob(id=id, lane=lane, **kwargs)


@pytest.fixture
def config(root):
    return make_config(root, lanes={"codex": {"max_parallel": 1}, "gemini": {}, "off": {"adapter": "fake", "enabled": False}})


def by_id(plans):
    return {item.job_id: item for item in plans}


# -- tiers -------------------------------------------------------------------------


def test_each_job_gets_its_own_tier_with_reasons(config):
    plans = by_id(plan([job("a", task_type="build"), job("b", task_type="translation"),
                        job("c", brief="Sketch the architecture of the sync service.")], {}, NOW, config, rules=RULES))
    assert (plans["a"].effort, plans["b"].effort, plans["c"].effort) == ("high", "low", "xhigh")
    assert all(item.reasons for item in plans.values())
    assert plans["a"].reasons == ("task type build defaults to high",)


def test_a_stated_tier_is_kept_but_never_above_an_owner_cap(config):
    plans = by_id(plan([job("a", effort="medium", effort_reason="card"), job("b", lane="gemini", effort="ultra")],
                       {}, NOW, config, rules=RULES))
    assert plans["a"].effort == "medium" and plans["a"].reasons == ("medium as stated (card)",)
    assert plans["b"].effort == "high"
    assert "lane gemini is capped at high until 2026-01-10T00:00:00+00:00: lowered from ultra to high" in plans["b"].reasons


def test_low_quota_lowers_non_critical_jobs_one_tier(config):
    quota = {"codex": state("codex", used=90.0)}
    plans = by_id(plan([job("a", task_type="build"), job("b", task_type="build", critical=True),
                        job("c", task_type="translation")], quota, NOW, config, rules=RULES))
    assert plans["a"].effort == "medium"
    assert "lane codex has 10% of its quota left (10 min, resets 2026-01-05T15:20:00+00:00): lowered from high to medium" in plans["a"].reasons
    assert plans["b"].effort == "high" and "critical job, not lowered" in plans["b"].reason
    assert plans["c"].effort == "low" and "already at the lowest tier" in plans["c"].reason


def test_critical_priority_setting(config):
    settings = PlannerSettings(critical_priority=5)
    quota = {"codex": state("codex", used=95.0)}
    plans = by_id(plan([job("a", task_type="build", priority=5), job("b", task_type="build", priority=4)],
                       quota, NOW, config, rules=RULES, settings=settings))
    assert plans["a"].effort == "high" and plans["b"].effort == "medium"


def test_enough_quota_changes_nothing(config):
    plans = plan([job("a", task_type="build")], {"codex": state("codex", used=50.0)}, NOW, config, rules=RULES)
    assert plans[0].effort == "high" and plans[0].reasons == ("task type build defaults to high",)


# -- suggestions --------------------------------------------------------------------


def test_a_window_resetting_soon_with_unused_quota_gives_a_suggestion_not_an_upgrade(config):
    quota = {"codex": state("codex", used=30.0, minutes_left=40.0), "gemini": state("gemini", used=95.0, minutes_left=20.0)}
    jobs = [job("a", task_type="translation"), job("b", lane="gemini"), job("c", blocked_by=("a",))]
    found = suggestions(quota, jobs, NOW)
    assert len(found) == 1
    (item,) = found
    assert item.lane == "codex" and item.unused_percent == 70 and item.unused_minutes == 70 and item.job_ids == ("a",)
    assert "resets in 40 min with 70% (70 min) of its quota unused" in item.message
    assert "advice only" in item.message
    assert by_id(plan(jobs, quota, NOW, config, rules=RULES))["a"].effort == "low"  # never raised


def test_suggestion_thresholds(config):
    quota = {"codex": state("codex", used=30.0, minutes_left=90.0)}
    assert suggestions(quota, [], NOW) == []
    assert suggestions(quota, [], NOW, PlannerSettings(suggest_reset_minutes=120))[0].job_ids == ()
    assert suggestions(quota, [], NOW, PlannerSettings(suggest_reset_minutes=120, suggest_unused_percent=70)) == []
    assert suggestions({"codex": state("codex", used=0.0, budget=0.0, minutes_left=10)}, [], NOW) == []


# -- order -------------------------------------------------------------------------------


def test_order_by_readiness_priority_and_quota_pressure(config):
    quota = {"codex": state("codex", used=80.0), "gemini": state("gemini", used=10.0)}
    jobs = [
        job("blocked", priority=9, blocked_by=("x", "y")),
        job("codex-low", priority=1),
        job("gemini-low", lane="gemini", priority=1),
        job("urgent", priority=5),
    ]
    plans = plan(jobs, quota, NOW, config, rules=RULES)
    assert [item.job_id for item in plans] == ["urgent", "gemini-low", "codex-low", "blocked"]
    assert [item.order for item in plans] == [1, 2, 3, 4]
    assert plans[-1].reasons[-1] == "waits for x, y"


def test_hard_caps_are_reported_and_never_changed(config):
    running = [JobView("r1", "codex", "light", "normal", 15.0, started_at=NOW - timedelta(minutes=5))]
    jobs = [job("capped", priority=9), job("disabled", lane="off", priority=9), job("free", lane="gemini")]
    plans = by_id(plan(jobs, {}, NOW, config, rules=RULES, running=running))
    assert plans["capped"].held_by == ("lane codex max_parallel 1 reached",)
    assert plans["disabled"].held_by == ("lane off disabled",)
    assert plans["free"].order == 1 and plans["free"].held_by == ()
    assert config.lanes["codex"].max_parallel == 1 and not config.lanes["off"].enabled


def test_input_order_breaks_ties(config):
    plans = plan([job("one"), job("two"), job("three")], {}, NOW, config, rules=RULES)
    assert [item.job_id for item in plans] == ["one", "two", "three"]


# -- full power ------------------------------------------------------------------------------


def test_full_power_puts_jobs_at_the_lane_top_under_ceilings_and_caps(config):
    power = PowerState(who="owner", started_at=NOW - timedelta(minutes=5), until=NOW + timedelta(hours=1))
    quota = {"codex": state("codex", used=95.0)}
    jobs = [job("a", task_type="build"), job("b", task_type="translation"), job("c", lane="gemini")]
    plans = by_id(plan(jobs, quota, NOW, config, rules=RULES, power=power))
    assert plans["a"].effort == "xhigh" and plans["a"].reasons[0].startswith("full power until")
    assert plans["b"].effort == "medium" and "task type translation is capped at medium" in plans["b"].reason
    assert plans["c"].effort == "high"  # the dated cap holds even under full power


def test_full_power_after_its_end_is_ignored(config):
    power = PowerState(who="owner", started_at=NOW - timedelta(hours=2), until=NOW - timedelta(minutes=1))
    assert plan([job("a", task_type="build")], {}, NOW, config, rules=RULES, power=power)[0].effort == "high"


# -- settings ---------------------------------------------------------------------------------


def test_settings_list_every_problem():
    with pytest.raises(EffortError) as caught:
        PlannerSettings.from_table({"low_quota_percent": 120, "suggest_reset_minutes": -1,
                                    "suggest_unused_percent": "x", "critical_priority": 1.5, "colour": 1})
    assert len(caught.value.problems) == 5


def test_settings_load_from_the_effort_table(tmp_path):
    (tmp_path / "trefoil.toml").write_text("[effort.planner]\nlow_quota_percent = 35\ncritical_priority = 3\n", encoding="utf-8")
    settings = load_settings(tmp_path)
    assert settings.low_quota_percent == 35 and settings.critical_priority == 3
    assert EffortRules.from_table({"planner": {"low_quota_percent": 35}}).default == "medium"


def test_full_power_lowers_to_a_ceiling_the_lane_accepts(config):
    rules = EffortRules.from_table({"ceilings": {"docs": "medium"}, "lanes": {"codex": {"efforts": ["low", "high", "xhigh"]}}})
    power = PowerState(who="owner", started_at=NOW - timedelta(minutes=5), until=NOW + timedelta(hours=1))
    [result] = plan([job("a", task_type="docs")], {}, NOW, config, rules=rules, power=power)
    assert result.effort == "low" and "lane codex does not accept medium: lowered to low" in result.reason
