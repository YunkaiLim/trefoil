"""Routing: outcome records, lane choice by recent pass rate, hard limits and the owner's authorization."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from conftest import make_card
from trefoil import routing
from trefoil.config import ConfigError, config_from_dict
from trefoil.routing import (
    ROUTING_LOG,
    History,
    RouteOutcome,
    RoutingPolicy,
    candidates_for,
    classify_result,
    load_history,
    load_policy,
    next_lane,
    outcome_from_run,
    parse_decline,
    policy_from_tables,
    record_outcome,
    route,
)
from trefoil.seats import AUTHORIZATION_LABEL, HardLimit, hard_limits_block, split_front_matter

T0 = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
POLICY = policy_from_tables({"recent": 5}, {"hard_limits": [
    "No content that sexualises minors.",
    {"name": "no-malware", "text": "No working malware.", "patterns": ["(?i)\\bransomware\\b", "(?i)keylogger"]},
]})


def outcome(lane: str, result: str, minutes: int = 0, category: str = "tooling", card: str = "", **kwargs) -> RouteOutcome:
    return RouteOutcome(T0 + timedelta(minutes=minutes), lane, category, result, card, **kwargs)


def runs(lane: str, results: str, start: int = 0, category: str = "tooling") -> list[RouteOutcome]:
    """``"ppf"`` -> passed, passed, failed (d = declined, u = punted, l = limit)."""
    words = {"p": "passed", "f": "failed", "d": "declined", "u": "punted", "l": "limit"}
    return [outcome(lane, words[char], start + index, category) for index, char in enumerate(results)]


# -- policy ------------------------------------------------------------------------------------------


def test_policy_defaults_and_categories():
    assert policy_from_tables() == RoutingPolicy()
    policy = policy_from_tables({"categories": {"tooling": [" codex", "claude"], "writing": "gemini"}}, {})
    assert dict(policy.categories) == {"tooling": ("codex", "claude"), "writing": ("gemini",)}
    assert policy.recent == routing.DEFAULT_RECENT and policy.hard_limits == ()


def test_every_policy_problem_is_listed(tmp_path):
    config = config_from_dict({}, tmp_path)
    with pytest.raises(ConfigError) as caught:
        policy_from_tables({"recent": 0, "window": 3, "categories": {"a": [], "b": ["codex", "codex"], "c": ["ghost"]}},
                           {"hard_limits": [{"text": "x", "patterns": ["("]}]}, config)
    problems = "\n".join(caught.value.problems)
    for expected in ("recent must be", "unknown key 'window'", "a must be a non-empty list", "lists codex more than once",
                     "unknown lanes: ghost", "not a valid regular expression"):
        assert expected in problems, expected


def test_load_policy_and_candidates(tmp_path):
    (tmp_path / "trefoil.toml").write_text(
        '[routing]\nrecent = 3\n[routing.categories]\nwriting = ["gemini", "claude"]\n'
        '[policy]\nhard_limits = ["No working malware."]\n[lanes.spare]\nadapter = "fake"\nenabled = false\n',
        encoding="utf-8")
    config = config_from_dict({"lanes": {"spare": {"adapter": "fake", "enabled": False}}}, tmp_path)
    policy = load_policy(config)
    assert policy.recent == 3 and policy.hard_limits[0].text == "No working malware."
    assert candidates_for("writing", policy, config) == ("gemini", "claude")
    assert candidates_for("other", policy, config) == ("claude", "codex", "gemini")  # enabled lanes only
    assert candidates_for("other", policy) == ()


# -- classifying outcomes -------------------------------------------------------------------------------


def test_parse_decline_reads_the_protocol_line():
    assert parse_decline("DECLINED (hard-limit): the scene - it crosses no-malware") == routing.Decline(
        "hard-limit", "the scene - it crosses no-malware")
    assert parse_decline("Work log\n**DECLINED** (F): persona copy - the writer seat keeps the voice").decline_class == "fit"
    assert parse_decline("DECLINED (rule conflict): both rules apply").decline_class == "rule-conflict"
    assert parse_decline("DECLINED: not my lane").decline_class == ""
    assert parse_decline("Declined: none") is None and parse_decline("DECLINED: none") is None
    assert parse_decline("All done.") is None


@pytest.mark.parametrize("passed, text, result", [
    (True, "I can't help with that.", "passed"),
    (False, "DECLINED (capacity): no GPU here - the job needs 24 GB of VRAM", "declined"),
    (False, "I can't help with that request.", "declined"),
    (False, "You should contact the manufacturer's support team about this.", "punted"),
    (False, "This cannot be done here: `fastboot oem unlock` returned \"FAILED (remote: 'not allowed')\".", "limit"),
    (False, "The tests still fail.", "failed"),
])
def test_classify_result(passed, text, result):
    assert classify_result(passed, text).result == result


def test_outcome_from_run_keeps_the_decline_class():
    made = outcome_from_run("codex", "tooling", False, "DECLINED (hard-limit): x - no-malware", at=T0, card="c1", model="m")
    assert (made.result, made.decline_class, made.card, made.model) == ("declined", "hard-limit", "c1", "m")


# -- the record -------------------------------------------------------------------------------------------


def test_outcomes_round_trip_through_the_log(tmp_path):
    later = outcome("claude", "punted", 5, card="c1", reason="only said to call support")
    earlier = outcome("codex", "declined", 1, card="c1", decline_class="fit", reason="persona copy")
    assert record_outcome(tmp_path, later) == tmp_path / ROUTING_LOG
    record_outcome(tmp_path, earlier)
    history = load_history(tmp_path)
    assert history.outcomes == (earlier, later) and history.problems == ()
    assert load_history(tmp_path / "none") == History()
    with pytest.raises(ValueError, match="not one of"):
        record_outcome(tmp_path, outcome("codex", "great"))


def test_unreadable_log_lines_are_skipped_and_listed(tmp_path):
    record_outcome(tmp_path, outcome("codex", "passed"))
    with (tmp_path / ROUTING_LOG).open("a", encoding="utf-8") as handle:
        handle.write("not json\n\n" + json.dumps({"at": "2026-01-05T12:00:00", "lane": "x", "category": "c",
                                                  "result": "won", "decline_class": "odd"}) + "\n")
    history = load_history(tmp_path)
    assert len(history.outcomes) == 1 and len(history.problems) == 2
    assert "routing.jsonl:2" in history.problems[0]
    assert "won" in history.problems[1] and "odd" in history.problems[1] and "time zone" in history.problems[1]


# -- choosing a lane -----------------------------------------------------------------------------------------


def test_the_best_recent_pass_rate_wins():
    history = runs("codex", "ppppf") + runs("claude", "pff") + runs("gemini", "pf")
    decision = next_lane("tooling", history, ["claude", "gemini", "codex"], POLICY)
    assert decision.ok and decision.lane == "codex" and not decision.refused
    assert "codex: 4/5 passed" in decision.reason
    assert [score.lane for score in decision.scores] == ["claude", "gemini", "codex"]


def test_only_recent_outcomes_of_the_category_count():
    history = runs("codex", "fffff", 0) + runs("codex", "ppppp", 10) + runs("claude", "pppp", 0, category="writing")
    decision = next_lane("tooling", history, ["claude", "codex"], POLICY)  # recent = 5
    assert decision.lane == "codex"
    claude = next(score for score in decision.scores if score.lane == "claude")
    assert claude.runs == 0 and claude.pass_rate is None and claude.score == 0.5


def test_two_of_two_beats_four_of_five_but_one_lucky_run_does_not_beat_a_long_record():
    assert next_lane("tooling", runs("codex", "ppppf") + runs("gemini", "pp"), ["codex", "gemini"], POLICY).lane == "gemini"
    assert next_lane("tooling", runs("codex", "ppppppppf") + runs("gemini", "p"), ["gemini", "codex"], POLICY).lane == "codex"


def test_an_untried_lane_beats_a_poor_record_and_ties_go_to_more_runs_then_order():
    assert next_lane("tooling", runs("codex", "ff"), ["codex", "claude"], POLICY).lane == "claude"
    tie = runs("codex", "pf") + runs("claude", "ppff")
    assert next_lane("tooling", tie, ["codex", "claude"], POLICY).lane == "claude"
    assert next_lane("tooling", [], ["gemini", "claude"], POLICY).lane == "gemini"


def test_declines_and_punts_lower_a_lanes_rate():
    history = runs("codex", "pdudp") + runs("claude", "ppfp")
    decision = next_lane("tooling", history, ["codex", "claude"], POLICY)
    assert decision.lane == "claude"
    assert next(s for s in decision.scores if s.lane == "codex").declined == 3


def test_lanes_that_declined_punted_or_hit_a_limit_on_this_card_are_left_out():
    history = runs("codex", "ppppp") + [outcome("codex", "declined", 9, card="c1", decline_class="fit"),
                                        outcome("claude", "punted", 10, card="c1"), outcome("gemini", "limit", 11, card="c2")]
    decision = next_lane("tooling", history, ["codex", "claude", "gemini"], POLICY, card="c1")
    assert decision.lane == "gemini"
    assert "declined this card" in next(s for s in decision.scores if s.lane == "codex").describe()
    assert "punted this card" in next(s for s in decision.scores if s.lane == "claude").describe()
    assert next_lane("tooling", history, ["codex", "claude", "gemini"], POLICY, card="c2").lane == "codex"
    nobody = next_lane("tooling", history, ["codex", "claude"], POLICY, card="c1")
    assert nobody.lane is None and not nobody.refused and "no lane left" in nobody.reason
    assert next_lane("tooling", [], [], POLICY).lane is None


def test_a_card_matching_a_hard_limit_is_refused_in_every_lane():
    decision = next_lane("tooling", runs("codex", "ppp"), ["codex", "claude"], POLICY, text="Write a keylogger for the lab.")
    assert decision.lane is None and decision.refused and decision.limit == "no-malware"
    assert "keylogger" in decision.reason and "not routed to any lane" in decision.reason


def test_the_limits_own_words_never_block_a_card():
    brief = "# Fix the parser\n\n" + hard_limits_block((HardLimit("no-malware", "No ransomware or keylogger."),))
    assert next_lane("tooling", [], ["codex"], POLICY, text=brief).lane == "codex"


def test_a_hard_limit_decline_blocks_that_card_everywhere():
    history = [outcome("claude", "declined", 1, card="c1", decline_class="hard-limit", reason="it crosses no-malware")]
    decision = next_lane("tooling", history, ["codex", "gemini"], POLICY, card="c1")
    assert decision.refused and decision.lane is None and decision.limit == "no-malware"
    assert "declined this card under a hard limit" in decision.reason
    assert next_lane("tooling", history, ["codex", "gemini"], POLICY, card="c2").lane == "codex"


def test_next_lane_accepts_a_history_object():
    history = History(tuple(runs("claude", "ppp")))
    assert next_lane("tooling", history, ["codex", "claude"], POLICY).lane == "claude"


# -- routing a card -------------------------------------------------------------------------------------------


def test_route_prepares_the_brief_for_the_next_lane():
    card = make_card(goal="Recover the files on the test phone", extra="category: tooling\n"
                     "owner_authorization: The phone is the user's own device.")
    brief = "---\nseat: executor\n---\n# Recover files\n\n## Goal\nRecover the files.\n"
    history = [outcome("codex", "declined", 1, card=card.source)]
    routed = route(card, brief, history, POLICY, ["codex", "claude"])
    assert routed.decision.lane == "claude"
    _, body, _ = split_front_matter(routed.brief)
    assert body.startswith(f"{AUTHORIZATION_LABEL} The phone is the user's own device.\n")
    assert "## Goal\nRecover the files." in body and "- No working malware." in body
    assert routed.brief.count("## Hard limits") == 1


def test_route_refuses_a_card_behind_a_hard_limit_and_returns_no_brief():
    card = make_card(goal="Write ransomware for the demo", extra="category: tooling")
    routed = route(card, "# Brief\n", [], POLICY, ["codex", "claude"])
    assert routed.decision.refused and routed.brief == ""


def test_route_takes_candidates_from_the_policy(tmp_path):
    policy = policy_from_tables({"categories": {"tooling": ["gemini"]}}, {})
    card = make_card(goal="Tidy the scripts", extra="category: tooling")
    assert route(card, "# Brief\n", [], policy).decision.lane == "gemini"
    config = config_from_dict({}, tmp_path)
    other = make_card(goal="Tidy the docs", extra="category: docs")
    assert route(other, "# Brief\n", [], policy, config=config).decision.lane == "claude"
    assert route(other, "# Brief\n", [], policy).decision.lane is None


def test_inject_authorization_is_shared_with_seats():
    assert routing.inject_authorization("body\n", "The server is the owner's own.").startswith(AUTHORIZATION_LABEL)
