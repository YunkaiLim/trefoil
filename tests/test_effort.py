from datetime import datetime, timedelta, timezone

import pytest

from trefoil.config import config_from_dict
from trefoil.effort import (
    EFFORTS,
    EffortError,
    EffortRules,
    LaneEffort,
    clamp,
    effort_problems,
    fallback_check,
    lane_cap,
    load_rules,
    lower,
    resolve_model,
    streak_check,
    tier,
    top_effort,
)

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)

TABLE = {
    "default": "medium",
    "premium_models": ["top-model"],
    "task_types": {"translation": "low", "build": "high"},
    "ceilings": {"translation": "medium"},
    "keywords": [
        {"pattern": r"(?i)\barchitecture\b", "tier": "xhigh"},
        {"pattern": r"(?i)\btypo\b", "tier": "low"},
    ],
    "size": [{"min_chars": 2000, "tier": "high"}, {"max_chars": 40, "tier": "low"}],
    "lanes": {
        "cheap": {"efforts": ["low", "medium", "high"], "models": {"low": "small-model"}},
        "premium": {
            "models": {"low": "small-model", "high": "mid-model", "xhigh": "top-model"},
            "approval_file": "PREMIUM_OK.txt",
        },
        "capped": {"max_effort": "high"},
        "dated": {"max_effort": "xhigh", "max_effort_until": "2026-01-12T00:00:00+00:00"},
        "ultra": {"premium_from": "max"},
    },
}


@pytest.fixture
def rules() -> EffortRules:
    return EffortRules.from_table(TABLE)


MEDIUM_BRIEF = "Rewrite the parser so that it reads the new format and keeps the old one working."


# -- configuration ---------------------------------------------------------------


def test_defaults_without_a_table():
    rules = EffortRules.from_table({})
    assert rules.default == "medium" and rules.streak_limit == 5 and rules.streak_window_minutes == 30
    assert rules.lane("anything") == LaneEffort(name="anything")


def test_table_is_read(rules):
    assert rules.task_types["build"] == "high"
    assert rules.lanes["premium"].models["xhigh"] == "top-model"
    assert rules.lanes["premium"].premium_models == ("top-model",)  # global premium models reach every lane
    assert rules.lanes["cheap"].efforts == ("low", "medium", "high")
    assert rules.lanes["dated"].max_effort_until == datetime(2026, 1, 12, tzinfo=timezone.utc)
    assert rules.lanes["capped"].approval == "CAPPED_OK.txt"


def test_every_problem_is_listed():
    bad = {
        "default": "huge",
        "colour": "blue",
        "task_types": {"translation": "giant"},
        "ceilings": "medium",
        "keywords": [{"pattern": "(", "tier": "high"}, {"pattern": "ok", "tier": "nope", "extra": 1}],
        "size": [{"min_chars": 10, "max_chars": 20, "tier": "low"}, {"tier": "low"}, {"min_chars": -1, "tier": "low"}],
        "streak_limit": 1,
        "streak_window_minutes": 0,
        "lanes": {
            "a": {"efforts": ["low", "mega"], "max_effort": "mega", "max_effort_until": "2026-01-12", "models": {"mega": ""}},
            "b": {"approval_file": "../x.txt", "premium_from": "top", "speed": 1},
            "c": {"max_effort_until": "2026-01-12T00:00:00+00:00"},
        },
    }
    with pytest.raises(EffortError) as caught:
        EffortRules.from_table(bad)
    problems = caught.value.problems
    expected = [
        "[effort] default must be one of",
        "[effort] unknown key 'colour'",
        "[effort.task_types] translation must be one of",
        "[effort.ceilings] must be a table",
        "#1 pattern '(' is not a valid regular expression",
        "#2 unknown key 'extra'",
        "#2 tier must be one of",
        "[[effort.size]] #1 needs exactly one of",
        "[[effort.size]] #2 needs exactly one of",
        "[[effort.size]] #3 min_chars must be a whole number",
        "streak_limit must be a whole number of 2 or more",
        "streak_window_minutes must be a positive number",
        "[effort.lanes.a] efforts must be a non-empty list",
        "[effort.lanes.a] max_effort must be one of",
        "[effort.lanes.a] max_effort_until must be a date-time with a UTC offset",
        "[effort.lanes.a] models: unknown tier 'mega'",
        "[effort.lanes.a] models.mega must be a model name",
        "[effort.lanes.b] unknown key 'speed'",
        "[effort.lanes.b] premium_from must be one of",
        "[effort.lanes.b] approval_file must be a plain file name",
        "[effort.lanes.c] max_effort_until needs max_effort",
    ]
    for fragment in expected:
        assert any(fragment in problem for problem in problems), (fragment, problems)
    assert len(problems) == len(expected)


def test_task_type_default_above_its_ceiling_is_refused():
    with pytest.raises(EffortError, match="above its ceiling"):
        EffortRules.from_table({"task_types": {"translation": "high"}, "ceilings": {"translation": "medium"}})


def test_effort_is_an_accepted_config_section_and_loads_from_the_file(tmp_path):
    config_from_dict({"effort": {"default": "low"}}, tmp_path)  # no "unknown section"
    (tmp_path / "trefoil.toml").write_text('[effort]\ndefault = "low"\n[effort.lanes.x]\nmax_effort = "high"\n', encoding="utf-8")
    rules = load_rules(tmp_path)
    assert rules.default == "low" and rules.lanes["x"].max_effort == "high"
    assert load_rules(tmp_path / "missing").default == "medium"


# -- choosing a tier ----------------------------------------------------------------


def test_default_tier_always_has_a_reason():
    choice = tier(MEDIUM_BRIEF, None, None, EffortRules())
    assert choice.effort == "medium" and choice.reasons == ("default tier medium",)
    choice = tier(MEDIUM_BRIEF, "misc", None, EffortRules())
    assert choice.reason == "default tier medium (no rule for task type misc)"


def test_task_type_default(rules):
    assert tier(MEDIUM_BRIEF, "build", None, rules).effort == "high"
    choice = tier(MEDIUM_BRIEF, "translation", None, rules)
    assert choice.effort == "low" and choice.reasons == ("task type translation defaults to low",)


def test_size_raises_long_briefs_and_lowers_short_ones(rules):
    long = tier("x" * 2500, None, None, rules)
    assert long.effort == "high" and "brief is 2500 chars (at least 2000): raised from medium to high" in long.reasons
    short = tier("Fix the header.", None, None, rules)
    assert short.effort == "low" and "lowered from medium to low" in short.reason
    assert tier("x" * 2500, "build", None, rules).reasons == ("task type build defaults to high",)  # already there


def test_keywords_override_and_the_highest_match_wins(rules):
    choice = tier("Fix a typo and redraw the architecture of the loader module.", None, None, rules)
    assert choice.effort == "xhigh"
    assert any("architecture" in reason and "xhigh instead of medium" in reason for reason in choice.reasons)
    assert tier("Fix one typo in the long settings page heading text.", "build", None, rules).effort == "low"


def test_task_type_ceiling_lowers_and_says_so(rules):
    choice = tier("Translate the architecture overview into the second language.", "translation", None, rules)
    assert choice.effort == "medium"
    assert choice.reasons[-1] == "task type translation is capped at medium: lowered from xhigh"


def test_lane_cap_clamps_with_a_reason(rules):
    choice = tier("Redesign the architecture of the job runner.", None, rules.lane("capped"), rules, NOW)
    assert choice.effort == "high"
    assert choice.reasons[-1] == "lane capped is capped at high: lowered from xhigh to high"


def test_dated_cap_applies_until_its_end(rules):
    dated = rules.lane("dated")
    assert clamp("ultra", dated, NOW).effort == "xhigh"
    assert "until 2026-01-12T00:00:00+00:00" in clamp("ultra", dated, NOW).reason
    assert clamp("ultra", dated, NOW + timedelta(days=8)).effort == "ultra"
    assert lane_cap(dated, None)[0] == "xhigh"  # no time given: the dated cap counts


def test_lane_that_does_not_accept_a_tier(rules):
    cheap = rules.lane("cheap")
    choice = clamp("persistent", cheap)
    assert choice.effort == "high" and choice.reasons == ("lane cheap does not accept persistent: lowered to high",)
    only_high = LaneEffort("odd", efforts=("high", "xhigh"))
    assert clamp("low", only_high).reasons == ("lane odd does not accept low: raised to high",)
    assert clamp("medium", cheap).reasons == ()


def test_a_capped_top_tier_is_never_silent(rules):
    """A lane that caps an ultra request says so instead of running a lower tier quietly."""
    choice = clamp("ultra", rules.lane("capped"), NOW)
    assert choice.effort == "high" and "lowered from ultra to high" in choice.reason


def test_top_effort(rules):
    assert top_effort(rules.lane("cheap")).effort == "high"
    assert top_effort(rules.lane("premium")).effort == "persistent"
    assert top_effort(rules.lane("dated"), NOW).effort == "xhigh"
    assert top_effort(rules.lane("dated"), NOW + timedelta(days=8)).effort == "persistent"


def test_lower_steps_down_one_accepted_tier(rules):
    assert lower("high") == "medium"
    assert lower("low") == "low"
    assert lower("high", LaneEffort("odd", efforts=("low", "high"))) == "low"


def test_effort_problems_for_stated_tiers(rules):
    assert effort_problems("xhigh", "translation", None, rules) == ["effort xhigh is above the ceiling medium for task type translation"]
    assert effort_problems("ultra", None, rules.lane("capped"), rules, NOW) == ["effort ultra is above the cap: lane capped is capped at high"]
    assert effort_problems("xhigh", None, rules.lane("cheap"), rules) == ["lane cheap does not accept effort xhigh (low, medium, high)"]
    assert effort_problems("medium", "translation", rules.lane("cheap"), rules) == []
    assert "unknown effort" in effort_problems("huge", None, None, rules)[0]


# -- streaks --------------------------------------------------------------------------


def history(*efforts, step=timedelta(minutes=2)):
    return [(NOW - step * (len(efforts) - index), effort) for index, effort in enumerate(efforts)]


def test_fifth_same_tier_in_a_row_is_refused():
    assert streak_check(history("high", "high", "high"), "high", NOW).ok
    result = streak_check(history("high", "high", "high", "high"), "high", NOW)
    assert not result.ok and "submission 5 in a row at high within 30 min" in result.refusal


def test_a_reason_allows_the_streak():
    result = streak_check(history("high", "high", "high", "high"), "high", NOW, reason="one batch of equal jobs")
    assert result.ok and "allowed because: one batch of equal jobs" in result.note
    assert not streak_check(history("high", "high", "high", "high"), "high", NOW, reason="  ").ok


def test_a_different_tier_or_an_old_submission_breaks_the_streak():
    assert streak_check(history("high", "high", "medium", "high", "high", "high"), "high", NOW).ok
    assert streak_check(history("high", "high", "high", "high"), "medium", NOW).ok
    assert streak_check(history("high", "high", "high", "high", step=timedelta(minutes=10)), "high", NOW).ok  # 40 min ago is out
    shuffled = list(reversed(history("high", "high", "high", "high")))
    assert not streak_check(shuffled, "high", NOW).ok


def test_streak_limits_are_configurable_and_checked():
    assert not streak_check(history("low"), "low", NOW, limit=2).ok
    with pytest.raises(ValueError):
        streak_check([], "low", NOW, limit=1)
    with pytest.raises(ValueError):
        streak_check([], "low", NOW, window_minutes=0)


# -- models and fallbacks -----------------------------------------------------------------


def test_resolve_model_uses_entries_from_their_tier_up(rules):
    lanes = rules.lanes
    assert resolve_model("premium", "high", lanes).model == "mid-model"
    medium = resolve_model("premium", "medium", lanes)
    assert medium.model == "small-model" and "its low entry" in medium.reason and not medium.premium
    top = resolve_model("premium", "ultra", lanes)
    assert top.model == "top-model" and top.premium and top.approval_file_needed == "PREMIUM_OK.txt"


def test_resolve_model_never_borrows_a_higher_tier():
    lanes = {"odd": LaneEffort("odd", models={"high": "mid-model"})}
    choice = resolve_model("odd", "low", lanes)
    assert choice.model == "mid-model" and "no entry at or below low" in choice.reason


def test_resolve_model_without_a_map_and_premium_by_tier(rules):
    plain = resolve_model("unknown", "high", rules.lanes)
    assert plain.model == "" and not plain.premium and plain.approval_file_needed is None
    ultra = resolve_model("ultra", "max", rules.lanes)
    assert ultra.premium and ultra.approval_file_needed == "ULTRA_OK.txt"
    assert not resolve_model("ultra", "xhigh", rules.lanes).premium


def test_fallback_to_a_premium_model_needs_that_lanes_approval(rules):
    """A tier chosen for the first lane becomes the premium model on a fallback lane."""
    problems = fallback_check("xhigh", ["cheap", "premium"], rules.lanes, approvals_present=())
    assert any("not valid on fallback lane cheap" in problem for problem in problems)
    problems = fallback_check("xhigh", ["unknown", "premium"], rules.lanes, approvals_present=())
    assert problems == [
        "effort xhigh becomes premium model top-model on fallback lane premium; add PREMIUM_OK.txt to the task "
        "folder, lower the effort, or remove premium from the fallbacks"
    ]
    assert fallback_check("xhigh", ["unknown", "premium"], rules.lanes, approvals_present={"PREMIUM_OK.txt"}) == []
    assert fallback_check("medium", ["cheap", "premium"], rules.lanes, approvals_present=()) == []


def test_fallback_never_downgrades_silently(rules):
    problems = fallback_check("ultra", ["unknown", "capped"], rules.lanes, approvals_present=(), now=NOW)
    assert len(problems) == 1 and "not valid on fallback lane capped" in problems[0]
    assert "lowered from ultra to high" in problems[0]
    assert fallback_check("ultra", ["dated"], rules.lanes, (), now=NOW + timedelta(days=8)) == []


def test_fallback_premium_by_tier_and_unknown_effort(rules):
    assert "becomes a premium tier on fallback lane ultra" in fallback_check("max", ["ultra"], rules.lanes, ())[0]
    assert fallback_check("max", ["ultra"], rules.lanes, {"ULTRA_OK.txt"}) == []
    assert "unknown effort" in fallback_check("mega", ["ultra"], rules.lanes, ())[0]


def test_efforts_are_the_card_tiers():
    from trefoil.cards import EFFORTS as CARD_EFFORTS

    assert EFFORTS is CARD_EFFORTS


# -- review fixes: a cap below the lane's lowest tier ----------------------------------------


def test_a_cap_below_every_accepted_tier_is_refused_at_load():
    with pytest.raises(EffortError) as caught:
        EffortRules.from_table({"lanes": {"x": {"efforts": ["high", "xhigh"], "max_effort": "medium"}}})
    assert caught.value.problems == [
        "[effort.lanes.x] max_effort 'medium' is below every tier the lane accepts (high, xhigh); lower efforts or raise the cap"
    ]


def test_clamp_and_top_effort_never_go_above_an_owner_cap():
    lane = LaneEffort(name="x", efforts=("high", "xhigh"), max_effort="medium")  # built by hand, past the loader
    clamped = clamp("xhigh", lane)
    assert clamped.effort == "medium" and "never raised above the cap" in clamped.reasons[-1]
    assert top_effort(lane).effort == "medium"
    open_lane = LaneEffort(name="y", efforts=("high", "xhigh"))
    assert clamp("low", open_lane).effort == "high"  # without a cap, below the lowest tier is still raised
