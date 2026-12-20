"""D51: a declined card goes to any lane that can take it, local models included; a handed-on
brief carries the owner's words first, then each analyst's section; and a research lane looks
through the owner's listed log folders before every task runs. Everything runs against a fake
queue with synthetic folders; no real log is read and nothing running is touched."""

import os
from datetime import timedelta

import pytest

from trefoil import ownerwords, research, routing
from trefoil.config import ConfigError
from trefoil.governor import HOLD, RELEASE, governor_settings_from_table
from trefoil.seats import render, split_front_matter

from test_owner_words import REQUEST, backdate, sealed
from test_quota_requeue import CopyQueue
from test_wiring import TIME_BOX, LoggingPueue, on_clock, task_folder, wired, write_config

ANALYSIS = "## Analysis from gemini\nTwo retries cover the timeouts in the logs.\n\n" \
           "## Analysis from claude\nStep 1 the client, step 2 the message.\n\n"


def laid_out(words=REQUEST, analysis=ANALYSIS, front="", goal="Retry uploads."):
    head = f"---\n{front}---\n" if front else ""
    return (f"{head}Owner's request, verbatim: {words}\n\n{analysis}# Upload retry\n\n## Goal\n{goal}\n"
            f"{TIME_BOX}\n")


@pytest.fixture
def pueue(clock):
    return LoggingPueue(clock)


# -- rerouting to any lane that can take the card -----------------------------------------------


def test_reroute_defaults_copy_to_any_lane():
    policy = routing.policy_from_tables({})
    assert (policy.reroute, policy.reroute_scope, policy.reroute_on, policy.max_reroutes) == (
        "copy", "all", ("declined", "punted"), 2)
    with pytest.raises(ConfigError, match="reroute_scope must be one of"):
        routing.policy_from_tables({"reroute_scope": "some"})


LOCAL_LANES = '[lanes.codex]\nmax_parallel = 2\n\n[lanes.claude]\nmax_parallel = 1\n\n[lanes.local]\nadapter = "codex"  # a local model behind a CLI that runs one\nmax_parallel = 1\n'
LOCAL_GROUPS = 'agents = "codex"\nwriters = "claude"\nlocal = "local"'


def decline_setup(root, clock, routing_extra=""):
    config = write_config(root, lanes=LOCAL_LANES, groups=LOCAL_GROUPS,
                          extra='[routing.categories]\nwriting = ["codex"]\n\n[routing]\n' + routing_extra)
    sealed(root, clock)
    queue = CopyQueue(clock, {"agents": 2, "writers": 1, "local": 1})
    name = task_folder(root, "scene", laid_out(analysis="", front="category: writing\n"), "medium")
    backdate(root / "work" / "scene", clock)
    queue.add(1, "Running", folder=name, started=clock(), label="scene", root=root)
    gov = wired(root, clock, queue, config)
    gov.tick("run")
    clock.advance(minutes=5)
    (root / "work" / "scene" / "REPORT.md").write_text("DECLINED (fit): not for this lane.\n", encoding="utf-8")
    on_clock(clock, root / "work" / "scene" / "REPORT.md")
    queue.finish(1)
    return gov, queue


def test_a_declined_card_goes_to_a_lane_outside_its_category_local_ones_included(root, clock):
    gov, queue = decline_setup(root, clock)
    [outcome] = gov.tick("run").outcomes
    # codex declined; the category lists only codex, so the other governed lanes are asked, in config order
    assert outcome.reroute_lane == "claude"
    [args] = queue.adds
    assert args[args.index("--group") + 1] == "writers"


def test_with_claude_declined_before_the_local_model_takes_the_card(root, clock):
    config = write_config(root, lanes=LOCAL_LANES, groups=LOCAL_GROUPS,
                          extra='[routing.categories]\nwriting = ["codex"]\n')
    routing.record_outcome(config.state_dir, routing.RouteOutcome(
        lane="claude", category="writing", result="declined", at=clock() - timedelta(hours=1),
        card=str(root / "work" / "scene")))
    gov, queue = decline_setup(root, clock)
    [outcome] = gov.tick("run").outcomes
    assert outcome.reroute_lane == "local"
    assert queue.adds[0][queue.adds[0].index("--group") + 1] == "local"


def test_category_scope_keeps_the_category_list(root, clock):
    gov, queue = decline_setup(root, clock, 'reroute_scope = "category"\n')
    [outcome] = gov.tick("run").outcomes
    assert not outcome.reroute_lane and not queue.adds
    assert any(note.startswith("not rerouted: no candidate lanes") for note in outcome.notes)


# -- the handoff order: the owner's words first, then each analyst ---------------------------------


@pytest.mark.parametrize("text,analysts,status", [
    (laid_out(), ("gemini", "claude"), "ok"),
    (laid_out(analysis=""), (), "ok"),
    ("Owner authorization: The device is the user's own.\n\n" + laid_out(analysis=""), (), "ok"),
    (f"# Upload retry\n\nOwner's request, verbatim: {REQUEST}\n", (), "late"),
    (laid_out(analysis="## Analysis from gemini\nok\n\n"), ("gemini", "claude"), "no-analysis"),
    (laid_out(analysis="## Analysis from gemini\n\n## Analysis from claude\nok\n\n"), ("gemini", "claude"),
     "empty-analysis"),
    (laid_out(analysis="") + "\n## Analysis from gemini\nlate\n", ("gemini",), "no-analysis"),
    ("# Tidy the docs\n", ("gemini",), "none"),
])
def test_order_reads_the_layout(text, analysts, status):
    assert ownerwords.order(text, {}, analysts).status == status


def test_a_rendered_brief_puts_the_owner_words_and_the_analyses_first():
    fields = dict(title="Add a retry", goal="Uploads retry.", why="Timeouts.", context="Read the client.",
                  acceptance=["tests pass"], your_call="the backoff", ask_first="x y", time_box_minutes=30, owner_request=REQUEST,
                  analyses={"gemini": "Two retries.", "claude": "Client first."})
    text = render("executor", fields)
    _, body, _ = split_front_matter(text)
    assert body.startswith(f"Owner's request, verbatim: {REQUEST}\n\n## Analysis from gemini\nTwo retries.")
    assert body.index("## Analysis from claude") < body.index("# Add a retry")
    assert ownerwords.order(text, {}, ("gemini", "claude")).status == "ok"


ANALYSTS = '[governor]\nanalysis_from = ["codex", "claude"]\n'
LAID = ANALYSIS.replace("gemini", "codex")


def test_a_brief_without_the_analysis_or_with_the_words_late_is_held(root, clock, pueue):
    write_config(root, lanes='[lanes.codex]\nmax_parallel = 3\n\n[lanes.claude]\n', extra=ANALYSTS)
    sealed(root, clock)
    pueue.add(1, folder=task_folder(root, "ready", laid_out(analysis=LAID), "medium"), root=root)
    pueue.add(2, folder=task_folder(root, "bare", laid_out(analysis="", goal="Retry big ones."), "medium"), root=root)
    pueue.add(3, folder=task_folder(root, "late", f"# Upload retry\n\nOwner's request, verbatim: {REQUEST}\n\n"
                                                  f"{LAID}## Goal\nRetry small ones.\n{TIME_BOX}\n", "medium"), root=root)
    pueue.add(4, folder=task_folder(root, "lead", laid_out(analysis="", front="seat: commander\n",
                                                           goal="Plan the retry."), "medium"), root=root)
    result = wired(root, clock, pueue).tick("shadow")
    assert result.decision(1).action == RELEASE
    assert any(r.startswith("handoff-order [no-analysis]: no ## Analysis from codex or ## Analysis from claude")
               for r in result.decision(2).reasons)
    assert any(r.startswith("handoff-order [late]") for r in result.decision(3).reasons)
    # the commander writes the breakdown, so its own brief needs none yet
    assert not any("handoff-order" in r for r in result.decision(4).reasons)


def test_handoff_order_note_and_off(root, clock, pueue):
    write_config(root, lanes='[lanes.codex]\nmax_parallel = 3\n\n[lanes.claude]\n',
                 extra=ANALYSTS + 'handoff_order = "note"\n')
    sealed(root, clock)
    pueue.add(1, folder=task_folder(root, "bare", laid_out(analysis=""), "medium"), root=root)
    decision = wired(root, clock, pueue).tick("shadow").decision(1)
    assert decision.action == RELEASE and any("handoff-order [no-analysis]" in n for n in decision.notes)
    write_config(root, lanes='[lanes.codex]\nmax_parallel = 3\n\n[lanes.claude]\n',
                 extra=ANALYSTS + 'handoff_order = "off"\n')
    decision = wired(root, clock, pueue).tick("shadow").decision(1)
    assert decision.action == RELEASE and not any("handoff-order" in n for n in decision.notes)


@pytest.mark.parametrize("table,problem", [
    ({"handoff_order": "strict"}, "handoff_order must be one of"),
    ({"analysis_from": ["nobody"]}, "analysis_from names an unknown lane"),
    ({"analysis_exempt_seats": ["boss"]}, "analysis_exempt_seats must be a list of seats"),
])
def test_invalid_handoff_settings(root, table, problem):
    with pytest.raises(ConfigError, match=problem):
        governor_settings_from_table(table, write_config(root))


# -- research before the run -------------------------------------------------------------------------


RESEARCH_LANES = '[lanes.codex]\nmax_parallel = 2\n\n[lanes.gemini]\nmax_parallel = 1\n'
RESEARCH_GROUPS = 'agents = "codex"\nlookers = "gemini"'


def research_config(root, extra=""):
    (root / "logs").mkdir(exist_ok=True)
    return write_config(root, lanes=RESEARCH_LANES, groups=RESEARCH_GROUPS, extra=(
        '[governor.research]\nlane = "gemini"\nlog_dirs = ["logs"]\n'
        'command = "look --task-dir {task_dir} --prompt-file {request} --out {report} {log_dirs}"\n' + extra))


def research_setup(root, clock, extra=""):
    config = research_config(root, extra)
    sealed(root, clock)
    queue = CopyQueue(clock, {"agents": 2, "lookers": 1})
    queue.add(1, folder=task_folder(root, "job", laid_out(analysis=""), "medium"), label="job", root=root)
    return config, queue


def test_a_task_waits_for_research_then_carries_it_into_its_brief(root, clock):
    config, queue = research_setup(root, clock)
    folder = root / "work" / "job"
    first = wired(root, clock, queue, config).tick("run")
    decision = first.decision(1)
    assert decision.action == HOLD and any(r.startswith("waiting for research: added task 3 (job-rs in group lookers")
                                           for r in decision.reasons)
    [args] = queue.adds
    assert args[args.index("--group") + 1] == "lookers" and "job-rs" in args and "--stashed" in args
    assert f"--task-dir {folder}" in args[-1] and str(root / "logs") in args[-1]
    request = (folder / research.REQUEST_FILE).read_text(encoding="utf-8")
    assert request.startswith(f"Owner's request, verbatim: {REQUEST}\n")  # the owner's words first, here too
    assert str(root / "logs") in request
    assert queue.tasks[1]["status"] == "Stashed"

    # the research task shows in the queue and runs; nothing new is added meanwhile
    queue.add(3, "Running", group="lookers", folder="job", started=clock(), label="job-rs", root=root)
    clock.advance(minutes=2)
    second = wired(root, clock, queue, config).tick("run")
    assert any(r.startswith("waiting for research task 3 (gemini)") for r in second.decision(1).reasons)
    assert len(queue.adds) == 1

    (folder / research.REPORT_FILE).write_text("## Reusable\n- tools/retry.py\n## Missed\nnone\n## Sources\n- logs\n",
                                               encoding="utf-8")
    queue.finish(3)
    clock.advance(minutes=1)
    third = wired(root, clock, queue, config).tick("run")
    assert third.decision(1).action == HOLD
    assert any("research from gemini was put into TASK.md" in r for r in third.decision(1).reasons)
    text = (folder / "TASK.md").read_text(encoding="utf-8")
    assert text.startswith(f"Owner's request, verbatim: {REQUEST}\n\n{research.BLOCK_BEGIN}\n## Research from gemini")
    assert text.index("tools/retry.py") < text.index("# Upload retry")

    clock.advance(seconds=30)
    assert wired(root, clock, queue, config).tick("run").decision(1).action == RELEASE
    assert len(queue.adds) == 1


def test_shadow_says_what_research_it_would_add(root, clock):
    config, queue = research_setup(root, clock)
    decision = wired(root, clock, queue, config).tick("shadow").decision(1)
    assert decision.action == HOLD and any(r.startswith("waiting for research: would add job-rs") for r in decision.reasons)
    assert not queue.adds and not (root / "work" / "job" / research.REQUEST_FILE).exists()


def test_failed_research_is_tried_again_then_holds_or_releases(root, clock):
    config, queue = research_setup(root, clock, 'attempts = 2\n')
    wired(root, clock, queue, config).tick("run")
    queue.add(3, "Running", group="lookers", folder="job", started=clock(), label="job-rs", root=root)
    queue.finish(3, {"Failed": 1})
    clock.advance(minutes=1)
    second = wired(root, clock, queue, config).tick("run")
    assert len(queue.adds) == 2 and second.decision(1).action == HOLD  # one more attempt
    queue.tasks[3]["status"] = "Running"
    queue.finish(3, {"Failed": 1})
    clock.advance(minutes=1)
    third = wired(root, clock, queue, config).tick("run")
    assert len(queue.adds) == 2
    assert any(r.startswith("research failed 2 times (task 3 ended") for r in third.decision(1).reasons)

    # written by hand, the report counts
    (root / "work" / "job" / research.REPORT_FILE).write_text("## Reusable\nnone\n", encoding="utf-8")
    clock.advance(minutes=1)
    assert any("was put into TASK.md" in r for r in wired(root, clock, queue, config).tick("run").decision(1).reasons)


def test_on_failure_release_and_note_mode(root, clock):
    config, queue = research_setup(root, clock, 'attempts = 1\non_failure = "release"\n')
    wired(root, clock, queue, config).tick("run")
    queue.add(3, "Running", group="lookers", folder="job", started=clock(), label="job-rs", root=root)
    queue.finish(3)  # ended without writing RESEARCH.md
    clock.advance(minutes=1)
    decision = wired(root, clock, queue, config).tick("run").decision(1)
    assert decision.action == RELEASE and any("released without it" in n for n in decision.notes)


def test_note_mode_adds_the_research_but_does_not_wait(root, clock):
    config, queue = research_setup(root, clock, 'mode = "note"\n')
    decision = wired(root, clock, queue, config).tick("run").decision(1)
    assert decision.action == RELEASE and len(queue.adds) == 1
    assert any(n.startswith("waiting for research: added task 3") for n in decision.notes)


def test_a_changed_brief_is_researched_again_but_the_research_block_is_not_a_change(root, clock):
    config, queue = research_setup(root, clock)
    folder = root / "work" / "job"
    wired(root, clock, queue, config).tick("run")
    queue.add(3, "Running", group="lookers", folder="job", started=clock(), label="job-rs", root=root)
    (folder / research.REPORT_FILE).write_text("## Reusable\nnone\n", encoding="utf-8")
    queue.finish(3)
    clock.advance(minutes=1)
    wired(root, clock, queue, config).tick("run")  # attached
    text = (folder / "TASK.md").read_text(encoding="utf-8")
    assert research.brief_fingerprint(text) == research.brief_fingerprint(laid_out(analysis=""))
    (folder / "TASK.md").write_text(text.replace("Retry uploads.", "Retry uploads and log each retry."),
                                    encoding="utf-8")
    clock.advance(minutes=1)
    decision = wired(root, clock, queue, config).tick("run").decision(1)
    assert decision.action == HOLD and len(queue.adds) == 2


def test_research_tasks_and_their_copies_are_not_researched_themselves(root, clock):
    config, queue = research_setup(root, clock)
    queue.add(2, group="lookers", folder="job", label="job-rs-rr", root=root)
    result = wired(root, clock, queue, config).tick("run")
    assert not any(r.startswith("waiting for research") for r in result.decision(2).reasons)
    assert research.is_research_label("job-rs") and research.is_research_label("job-rs-rr2")
    assert not research.is_research_label("jobs") and not research.is_research_label(None)


@pytest.mark.parametrize("table,problem", [
    ({"lane": "nobody", "log_dirs": ["x"], "command": "a {report}"}, "lane names an unknown lane"),
    ({"lane": "gemini", "command": "a {report}"}, "log_dirs must list the folders"),
    ({"lane": "gemini", "log_dirs": ["x"]}, "command must be the research lane's command"),
    ({"lane": "gemini", "log_dirs": ["x"], "command": "a {secret} {report}"}, "unknown placeholders: secret"),
    ({"lane": "gemini", "log_dirs": ["x"], "command": "a"}, "must pass {request} or {report}"),
    ({"lane": "gemini", "log_dirs": ["x"], "command": "a {report}", "group": "agents"}, "must be a [governor.groups] group"),
    ({"lane": "gemini", "log_dirs": ["x"], "command": "a {report}", "attempts": 9}, "attempts must be"),
    ({"lane": "gemini", "log_dirs": ["x"], "command": "a {report}", "on_failure": "skip"}, "on_failure must be"),
])
def test_invalid_research_settings(root, table, problem):
    config = write_config(root, lanes=RESEARCH_LANES, groups=RESEARCH_GROUPS)
    with pytest.raises(ConfigError, match=problem.replace("[", r"\[").replace("{", r"\{").replace("}", r"\}")):
        governor_settings_from_table({"groups": {"agents": "codex", "lookers": "gemini"}, "research": table}, config)


def test_no_research_table_means_no_research_step(root):
    settings = governor_settings_from_table({}, write_config(root))
    assert not settings.research.enabled


def test_attach_places_and_replaces_the_block():
    first = research.attach(laid_out(), "gemini", "one")
    assert first.index("## Analysis from claude") < first.index(research.BLOCK_BEGIN) < first.index("# Upload retry")
    again = research.attach(first, "gemini", "two")
    assert again.count(research.BLOCK_BEGIN) == 1 and "two" in again and "\none\n" not in again
    cut = research.attach("# Plain\n", "gemini", "x" * 900, max_chars=500)
    assert "cut at 500 characters" in cut and cut.index(research.BLOCK_BEGIN) < cut.index("# Plain")
    assert research.fill_command("a {log_dirs} {report}", {"log_dirs": ["one dir", "b"], "report": "r"}) == (
        "a 'one dir' b r" if os.name != "nt" else 'a "one dir" b r')
