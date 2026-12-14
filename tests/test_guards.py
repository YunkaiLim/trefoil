"""Guards: built-in rules, declarative TOML rules and their own examples. All offline."""

from __future__ import annotations

import textwrap
from datetime import timedelta
from pathlib import Path

import pytest

from trefoil import guards
from trefoil.guards import (
    BUILTIN_GUARDS,
    EXAMPLE_NOW,
    Examples,
    Guard,
    GuardContext,
    GuardError,
    GuardSettings,
    context_from_dict,
    evaluate,
    goal_key,
    load_guards,
    parse_rules,
    test_examples as run_examples,
    verdict,
    write_targets,
)

from conftest import make_config

REQUIRED_BUILTINS = {
    "effort-missing", "effort-streak", "time-box-missing", "time-box-absolute-clock", "rework-round-budget",
    "restart-same-goal", "premium-model-needs-approval", "failover-to-costlier-lane", "duplicate-goal-running",
    "disk-floor", "lane-script-changed-while-running", "brief-scope-vs-allowed-writes", "unsourced-conditional-rules",
    "review-evidence", "reviewer-leniency", "banned-asset-in-manifest", "public-action-needs-approval",
}  # fmt: skip
DOCS = Path(__file__).resolve().parents[1] / "docs" / "GUARDS.md"


def write_config(root: Path, text: str) -> None:
    (root / "trefoil.toml").write_text(textwrap.dedent(text), encoding="utf-8")


def ctx(**data) -> GuardContext:
    return context_from_dict(data)


def hit_names(context: GuardContext, *names: str) -> list[str]:
    chosen = [guard for guard in BUILTIN_GUARDS if not names or guard.name in names]
    return [hit.guard for hit in evaluate(context, chosen) if not hit.satisfied]


RULE = """
[[guards.rules]]
name = "time-box-required"
incident = "a job ran for hours with no stop point"
action = "refuse"
when.brief_missing = "(?i)time ?box"
examples.pass = [{ brief = "TIME BOX: 45 minutes" }]
examples.fail = [{ brief = "Fix it." }]
"""


# -- built-ins -------------------------------------------------------------------------


def test_every_required_builtin_exists_with_a_valid_action_and_examples():
    names = [guard.name for guard in BUILTIN_GUARDS]
    assert len(names) == len(set(names))
    assert REQUIRED_BUILTINS <= set(names)
    for guard in BUILTIN_GUARDS:
        assert guard.action in guards.ACTIONS or guard.action.startswith(guards.REQUIRE), guard.name
        assert guard.incident and guard.reason and guard.checks, guard.name
        assert guard.examples.passing and guard.examples.failing, guard.name


@pytest.mark.parametrize("guard", BUILTIN_GUARDS, ids=lambda guard: guard.name)
def test_every_builtin_guard_passes_and_fails_its_own_examples(guard):
    results = run_examples([guard])
    assert results and all(result.ok for result in results), guards.render_results(results)
    assert {result.expected for result in results} == {"pass", "fail"}


def test_guards_doc_has_a_row_for_every_builtin_guard():
    text = DOCS.read_text(encoding="utf-8")
    for guard in BUILTIN_GUARDS:
        assert f"| `{guard.name}` |" in text, guard.name


def test_builtin_examples_are_the_ones_the_registry_reports():
    results = run_examples(guards.builtin_guards())
    assert len(results) == sum(len(g.examples.passing) + len(g.examples.failing) for g in BUILTIN_GUARDS)
    assert "behaved as stated across 17 guard(s)" in guards.render_results(results)


# -- evaluate and verdict --------------------------------------------------------------


def test_a_satisfied_requirement_is_kept_and_does_not_block():
    hits = evaluate(ctx(folder="tasks/door_r3", files=["ROUND_OK.txt"]), BUILTIN_GUARDS)
    rounds = [hit for hit in hits if hit.guard == "rework-round-budget"]
    assert len(rounds) == 1 and rounds[0].satisfied and not rounds[0].blocking
    assert rounds[0].effect == "pass" and "approved by ROUND_OK.txt" in rounds[0].describe()


def test_verdict_takes_the_strongest_effect():
    context = ctx(brief="Deploy the site. If the build fails, skip the preview.", folder="tasks/site_r3",
                  profile={"effort": "medium", "time_box_minutes": 30})
    hits = evaluate(context, BUILTIN_GUARDS)
    effects = {hit.guard: hit.effect for hit in hits}
    assert effects == {"rework-round-budget": "require", "unsourced-conditional-rules": "warn",
                       "public-action-needs-approval": "require"}
    assert verdict(hits) == "require"
    assert verdict([]) == "pass"
    refused = evaluate(ctx(brief="Fix it.", profile={"effort": "low"}), BUILTIN_GUARDS)
    assert verdict(refused) == "refuse" and [h.guard for h in refused] == ["time-box-missing"]
    assert "Verdict: refuse" in guards.render_hits(refused)
    assert guards.render_hits([]) == "No guard fired."


def test_a_guard_that_raises_becomes_a_hit_instead_of_passing_silently():
    def broken(_ctx):
        raise KeyError("lane")

    blocking = Guard("broken", "x", lambda c: True, broken, "refuse", "r", Examples())
    warning = Guard("broken-warn", "x", lambda c: True, broken, "warn", "r", Examples())
    hits = evaluate(ctx(), [blocking, warning])
    assert [(hit.guard, hit.action) for hit in hits] == [("broken", "hold"), ("broken-warn", "warn")]
    assert "KeyError" in hits[0].evidence and hits[0].blocking


def test_hits_carry_their_incident_and_serialise():
    (hit,) = evaluate(ctx(profile={"effort": "ultra"}), [g for g in BUILTIN_GUARDS if g.name == "premium-model-needs-approval"])
    data = hit.to_dict()
    assert data["effect"] == "require" and data["incident"].startswith("bulk work") and hit.required_file == "PREMIUM_OK.txt"


# -- specific built-in behaviour -------------------------------------------------------


def test_effort_streak_counts_only_submissions_inside_the_window_and_the_same_tier():
    history = [{"effort": "high", "minutes_ago": m} for m in (29, 20, 10)] + [{"kind": "cancel", "effort": "high", "minutes_ago": 1}]
    assert hit_names(ctx(profile={"effort": "high"}, history=history), "effort-streak") == []
    history.append({"effort": "high", "minutes_ago": 5})
    assert hit_names(ctx(profile={"effort": "high"}, history=history), "effort-streak") == ["effort-streak"]
    settings = {"effort_streak": 6}
    assert hit_names(ctx(profile={"effort": "high"}, history=history, settings=settings), "effort-streak") == []


def test_time_box_clock_detection_ignores_durations_and_other_lines():
    passing = ["TIME BOX: 1 hour from the run's own start.", "Deploy notes at 10:30 are elsewhere.\nTime box: 40 minutes.",
               "时间盒：45 分钟。", "Time box: 3 rounds or 90 minutes, whichever comes first."]
    for brief in passing:
        assert hit_names(ctx(brief=brief), "time-box-absolute-clock") == [], brief
    for brief in ("Timebox until 2026-03-01.", "time-boxed to 7 p.m.", "时限：3点前停止"):
        assert hit_names(ctx(brief=brief), "time-box-absolute-clock") == ["time-box-absolute-clock"], brief


def test_round_numbers_come_from_the_folder_the_profile_or_the_brief():
    assert hit_names(ctx(folder="work/round-4"), "rework-round-budget") == ["rework-round-budget"]
    assert hit_names(ctx(brief="第3轮：修正门的贴图"), "rework-round-budget") == ["rework-round-budget"]
    assert hit_names(ctx(folder="work/door_r3", settings={"round_budget": 3}), "rework-round-budget") == []
    assert hit_names(ctx(folder="work/attr3"), "rework-round-budget") == []


def test_restarts_only_count_cancels_of_the_same_goal_family():
    other = [{"kind": "cancel", "goal": "Another goal", "hours_ago": h} for h in (3, 1)]
    submits = [{"kind": "submit", "goal": "Fix the form", "hours_ago": h} for h in (3, 1)]
    assert hit_names(ctx(profile={"goal": "Fix the form"}, history=other + submits), "restart-same-goal") == []


def test_duplicate_detection_ignores_finished_entries_of_other_goals():
    snapshot = {"running": [{"id": "1", "goal": "Paint the fence", "folder": "tasks/fence"}, "not-a-table"]}
    assert hit_names(ctx(profile={"goal": "Fix the gate"}, folder="tasks/gate", snapshot=snapshot), "duplicate-goal-running") == []


def test_goal_key_removes_case_punctuation_and_round_markers():
    assert goal_key("Fix the Login form (r2)!") == goal_key("fix the login form") == "fix the login form"
    assert goal_key("修复登录页 第2轮") == goal_key("修复登录页")


def test_write_targets_reads_write_clauses_and_output_sections_only():
    brief = textwrap.dedent("""\
        Read `docs/spec.md` and see assets/ref/front.png for the style.
        Render the turntable to `out/turntable.mp4`, then copy it from out/turntable.mp4 to share/clips/.
        Use and/or as you see fit.

        ## Outputs
        - out/report.md
        - logs\\run.txt

        ## Notes
        - tools/helper.py is read-only
        """)
    assert write_targets(brief) == ["out/turntable.mp4", "share/clips", "out/report.md", "logs/run.txt"]


def test_allowed_writes_accept_globs_folders_and_the_task_folder():
    brief = "Write `out/a/b.png`, save `tasks/t1/notes.txt` and export `exports/x.fbx`."
    base = {"brief": brief, "folder": "tasks/t1"}
    assert hit_names(ctx(**base, profile={"allowed_writes": ["out/**", "exports"]}), "brief-scope-vs-allowed-writes") == []
    found = evaluate(ctx(**base, profile={"allowed_writes": ["out/*.png"]}), [g for g in BUILTIN_GUARDS if g.name == "brief-scope-vs-allowed-writes"])
    assert "out/a/b.png, exports/x.fbx" in found[0].evidence


def test_public_actions_respect_negation_in_the_same_clause_only():
    assert hit_names(ctx(brief="Do not deploy. Run the tests."), "public-action-needs-approval") == []
    assert hit_names(ctx(brief="Never push to main. Then deploy the docs site."), "public-action-needs-approval") == ["public-action-needs-approval"]
    assert hit_names(ctx(brief="不要发布任何内容。"), "public-action-needs-approval") == []


def test_unsourced_conditionals_accept_a_custom_citation_pattern():
    brief = "If the mesh is too heavy, use the proxy instead [rule-7]."
    assert hit_names(ctx(brief=brief), "unsourced-conditional-rules") == ["unsourced-conditional-rules"]
    assert hit_names(ctx(brief=brief, settings={"citation_pattern": r"\[rule-\d+\]"}), "unsourced-conditional-rules") == []


def test_review_evidence_reads_sizes_in_several_forms():
    review = {"items": 2, "evidence": [{"path": "a.png", "size": "1920x1080"}, {"path": "b.png", "size": [800, 600]}]}
    (hit,) = evaluate(ctx(records={"review": review}), [g for g in BUILTIN_GUARDS if g.name == "review-evidence"])
    assert "b.png is 800x600" in hit.evidence and "a.png" not in hit.evidence


# -- declarative rules -----------------------------------------------------------------


def test_project_rules_load_from_trefoil_toml_next_to_the_builtins(root):
    write_config(root, RULE)
    loaded = load_guards(root)
    assert loaded.names[: len(BUILTIN_GUARDS)] == tuple(g.name for g in BUILTIN_GUARDS)
    rule = loaded.get("time-box-required")
    assert rule is not None and rule.source == "trefoil.toml" and rule.reason == rule.incident
    assert all(result.ok for result in run_examples([rule]))
    (hit,) = evaluate(ctx(brief="Fix it."), [rule])
    assert hit.action == "refuse" and "brief has no match" in hit.evidence


def test_a_rule_without_examples_does_not_load(root):
    write_config(root, """
        [[guards.rules]]
        name = "no-tests"
        incident = "something happened"
        action = "warn"
        when.brief_regex = "x"
        """)
    with pytest.raises(GuardError) as error:
        load_guards(root)
    assert error.value.problems == ["[[guards.rules]] 'no-tests' needs examples.pass and examples.fail "
                                    "(lists of contexts); a rule without tests does not load"]


@pytest.mark.parametrize("examples, message", [
    ('examples.pass = [{ brief = "a" }]', "examples.fail must be a non-empty list of contexts"),
    ('examples.pass = []\nexamples.fail = [{ brief = "b" }]', "examples.pass must be a non-empty list of contexts"),
    ('examples.pass = [{ brief = "a" }]\nexamples.fail = [{ breif = "b" }]', "examples.fail[1] unknown key 'breif'"),
])
def test_rules_with_incomplete_examples_do_not_load(examples, message):
    rule = {"name": "r", "incident": "i", "action": "warn", "when": {"brief_regex": "x"}}
    import tomllib

    rule["examples"] = tomllib.loads(examples)["examples"]
    with pytest.raises(GuardError) as error:
        parse_rules([rule])
    assert any(message in problem for problem in error.value.problems), error.value.problems


def test_every_rule_problem_is_listed_at_once(root):
    write_config(root, """
        [guards]
        disabled = ["no-such-guard"]
        round_budget = 0

        [[guards.rules]]
        name = "Bad Name"
        incident = ""
        action = "explode"
        colour = "red"
        when.brief_regex = "("
        when.sky_is = "blue"
        examples.pass = [{ brief = "a" }]
        examples.fail = [{ brief = "b" }]

        [[guards.rules]]
        name = "effort-missing"
        incident = "clash"
        action = "require:../escape.txt"
        when.history_count = { n = 0 }
        examples.pass = [{ brief = "a" }]
        examples.fail = [{ brief = "b" }]
        """)
    with pytest.raises(GuardError) as error:
        load_guards(root)
    problems = "\n".join(error.value.problems)
    for expected in (
        "[guards] round_budget must be a whole number of 1 or more",
        "[guards] disabled names an unknown built-in guard 'no-such-guard'",
        "unknown key 'colour'",
        "name must be lower-case letters, digits and '-'",
        "incident must say which failure",
        "action must be one of refuse, hold, warn or require:<file> (got 'explode')",
        "when.brief_regex is not a valid regular expression",
        "unknown matcher 'sky_is'",
        "'effort-missing' name is already used by another guard",
        "require:<file> needs a plain file name",
        "same_goal_within_minutes must be a positive number",
        "n must be a whole number of 1 or more",
    ):
        assert expected in problems, expected


def rule_with(when: dict, action: str = "hold", **examples) -> Guard:
    (guard,) = parse_rules([{"name": "r", "incident": "i", "action": action, "when": when,
                             "examples": {"pass": examples.get("passing", [{}]), "fail": examples.get("failing", [{}])}}])
    return guard


@pytest.mark.parametrize("when, firing, quiet", [
    ({"brief_regex": "(?i)engine lock"}, {"brief": "Take the ENGINE LOCK first."}, {"brief": "No locks."}),
    ({"brief_missing": "PREFLIGHT"}, {"brief": "go"}, {"brief": "write PREFLIGHT.md"}),
    ({"folder_regex": r"_r\d+$"}, {"folder": "tasks\\door_r4"}, {"folder": "tasks/door"}),
    ({"files_missing": ["PREFLIGHT.md", "EFFORT.txt"]}, {"files": ["PREFLIGHT.md"]}, {"files": ["preflight.md", "EFFORT.txt"]}),
    ({"files_present": "**/*.blend"}, {"files": ["scenes/a.blend"]}, {"files": ["a.fbx"]}),
    ({"lane_in": ["lane-b"]}, {"profile": {"lane": "lane-b"}}, {"profile": {"lane": "lane-a"}}),
    ({"effort_in": ["max", "ultra"]}, {"profile": {"effort": "ultra"}}, {"profile": {"effort": "high"}}),
    ({"resources_in": ["slot:engine", "vram_mb"]}, {"profile": {"resources": ["vram_mb: 6000"]}}, {"profile": {"resources": ["slot:browser"]}}),
    ({"history_count": {"same_goal_within_minutes": 120, "n": 2}},
     {"profile": {"goal": "Bake lights"}, "history": [{"goal": "bake lights", "minutes_ago": m} for m in (90, 30)]},
     {"profile": {"goal": "Bake lights"}, "history": [{"goal": "bake lights", "minutes_ago": m} for m in (200, 30)]}),
    ({"history_count": {"same_goal_within_minutes": 120, "n": 1, "kinds": ["outcome"]}},
     {"profile": {"goal": "Bake"}, "history": [{"kind": "outcome", "state": "failed", "goal": "Bake", "minutes_ago": 5}]},
     {"profile": {"goal": "Bake"}, "history": [{"kind": "submit", "goal": "Bake", "minutes_ago": 5}]}),
])
def test_each_matcher_fires_on_its_condition(when, firing, quiet):
    guard = rule_with(when)
    assert [hit.guard for hit in evaluate(ctx(**firing), [guard])] == ["r"]
    assert evaluate(ctx(**quiet), [guard]) == []


def test_matchers_are_joined_by_and():
    guard = rule_with({"lane_in": "lane-b", "brief_regex": "render"})
    assert evaluate(ctx(brief="render it", profile={"lane": "lane-a"}), [guard]) == []
    (hit,) = evaluate(ctx(brief="render it", profile={"lane": "lane-b"}), [guard])
    assert hit.evidence == "lane lane-b is one of lane-b; brief matches 'render': 'render'"


def test_a_require_rule_is_satisfied_by_its_file():
    guard = rule_with({"effort_in": "max"}, action="require:MAX_OK.txt")
    (hit,) = evaluate(ctx(profile={"effort": "max"}, files=["MAX_OK.txt"]), [guard])
    assert hit.satisfied and verdict([hit]) == "pass"
    (hit,) = evaluate(ctx(profile={"effort": "max"}), [guard])
    assert hit.effect == "require" and "needs MAX_OK.txt in the task folder" in hit.describe()


def test_test_examples_reports_a_rule_whose_examples_are_wrong():
    guard = rule_with({"brief_regex": "x"}, passing=[{"brief": "x marks it"}], failing=[{"brief": "nothing"}])
    results = run_examples([guard])
    assert [(r.expected, r.ok) for r in results] == [("pass", False), ("fail", False)]
    report = guards.render_results(results)
    assert "FAIL r examples.pass[1]: unexpected hit" in report and "FAIL r examples.fail[1]: the guard did not fire" in report
    assert report.endswith("0/2 examples behaved as stated across 1 guard(s).")


def test_disabled_builtins_are_left_out(root):
    write_config(root, '[guards]\ndisabled = ["effort-streak", "disk-floor"]\n')
    names = load_guards(root).names
    assert "effort-streak" not in names and "disk-floor" not in names and "effort-missing" in names


# -- settings and contexts -------------------------------------------------------------


def test_settings_come_from_the_table_and_default_from_the_config(root):
    config = make_config(root, lanes={"cheap": {"adapter": "fake", "cost_weight": 1}, "dear": {"adapter": "fake", "cost_weight": 4}},
                         hardware={"thresholds": {"disk_free_mb_min": 20000}})
    loaded = guards.guard_set_from_table({"round_budget": 3, "deny_assets": "*_tmp"}, config=config)
    assert loaded.settings.round_budget == 3 and loaded.settings.deny_assets == ("*_tmp",)
    assert loaded.settings.lane_costs["dear"] == 4 and loaded.settings.disk_free_mb_min == 20000
    context = loaded.context(EXAMPLE_NOW, profile={"lane": "dear", "failover_from": "cheap"}, snapshot={"disk_free_mb": 1000})
    assert {hit.guard for hit in loaded.evaluate(context)} >= {"failover-to-costlier-lane", "disk-floor"}


def test_bad_settings_list_every_problem():
    with pytest.raises(GuardError) as error:
        GuardSettings.from_table({"effort_streak": 1, "leniency_threshold": -1, "premium_efforts": ["huge"],
                                  "lane_costs": {"a": 0}, "citation_pattern": "(", "colour": 1, "rules": []})
    assert len(error.value.problems) == 6


def test_contexts_from_mappings_resolve_relative_history_and_report_bad_keys():
    context = ctx(now="2026-02-01T10:00:00+00:00", history=[{"kind": "cancel", "hours_ago": 2}, {"at": "2026-02-01T09:30:00+00:00"}])
    assert [event.at.hour for event in context.history] == [8, 9] and context.history[1].kind == "submit"
    assert context.now - context.history[0].at == timedelta(hours=2)
    with pytest.raises(GuardError) as error:
        context_from_dict({"brief": 3, "history": [{"minutes_ago": 1, "hours_ago": 1}, {"at": "yesterday"}], "files": "x", "sky": 1})
    problems = "\n".join(error.value.problems)
    for expected in ("unknown key 'sky'", "brief must be text", "files must be a list", "give one of at, minutes_ago or hours_ago",
                     "at must be a date-time with a UTC offset"):
        assert expected in problems


def test_folder_listing_matches_globs_without_case():
    context = ctx(files=["Sub\\Dir\\Shot.PNG", "EFFORT.txt"])
    assert context.has_file("effort.TXT") and context.matching_files("sub/**/*.png") == ["Sub/Dir/Shot.PNG"]
    assert not context.has_file("*.png")  # a single * stays in the top folder


# -- proposals -------------------------------------------------------------------------


def test_accepting_a_proposal_that_is_missing_or_broken_changes_nothing(root):
    state = root / ".trefoil"
    with pytest.raises(GuardError):
        guards.accept_proposal(root, "unknown-nothing", state)
    folder = guards.proposals_dir(state)
    folder.mkdir(parents=True)
    (folder / "bad-rule.toml").write_text(RULE.replace("time-box-required", "bad-rule").replace('"Fix it."', '"TIME BOX: 5 min"'), encoding="utf-8")
    write_config(root, "[limits]\nlight = 2\n")
    before = (root / "trefoil.toml").read_bytes()
    with pytest.raises(GuardError) as error:
        guards.accept_proposal(root, "bad-rule", state)
    assert "bad-rule examples.fail[1]: the guard did not fire" in error.value.problems
    assert (root / "trefoil.toml").read_bytes() == before and guards.list_proposals(state) == [folder / "bad-rule.toml"]
