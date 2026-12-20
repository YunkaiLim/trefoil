"""D49 and D50: the owner's words are sealed, compared at every release and screened at the
finish; a card a lane declined before doing any work can be copied to the next lane.
Everything runs against a fake queue; nothing is started, paused, killed or restarted."""

import json
import os
from datetime import timedelta

import pytest

from trefoil import ownerwords, routing
from trefoil.config import ConfigError
from trefoil.governor import HOLD, RELEASE, governor_settings_from_table
from trefoil.seats import render, split_front_matter

from test_quota_requeue import CopyQueue
from test_wiring import TIME_BOX, LoggingPueue, on_clock, task_folder, wired, write_config

REQUEST = "Make the upload retry twice, then show the error to the user."
LANES = '[lanes.codex]\nmax_parallel = 2\n\n[lanes.claude]\nmax_parallel = 1\n'
GROUPS = 'agents = "codex"\nwriters = "claude"'
CATEGORIES = '[routing.categories]\nwriting = ["codex", "claude"]\n'


@pytest.fixture
def pueue(clock):
    return LoggingPueue(clock)


def brief(words=REQUEST, front="", extra="", goal="Retry uploads."):
    head = f"---\n{front}---\n" if front else ""
    return f"{head}Owner's request, verbatim: {words}\n\n# Upload retry\n\n## Goal\n{goal}\n{TIME_BOX}\n{extra}"


def sealed(root, clock, words=REQUEST):
    return ownerwords.seal(root / ".trefoil", words, at=clock())[0]


def backdate(folder, clock, minutes=60):
    """Files written before the run: older than the task's start on the test clock."""
    stamp = (clock() - timedelta(minutes=minutes)).timestamp()
    for path in folder.rglob("*"):
        os.utime(path, (stamp, stamp))


# -- the seal store and the comparison ----------------------------------------------------------


def test_a_seal_is_kept_once_and_an_edited_seal_vouches_for_nothing(root, clock):
    first, added = ownerwords.seal(root, "  Keep   it short.\n", at=clock())
    again, added_again = ownerwords.seal(root, "Keep it short.", at=clock())
    assert added and not added_again and first.id == again.id == ownerwords.fingerprint("Keep it short.")
    assert ownerwords.fingerprint("keep it short.") != first.id  # case is part of the words
    path = root / ownerwords.SEAL_FILE
    record = json.loads(path.read_text(encoding="utf-8"))
    record["text"] = "Keep it long."
    path.write_text(json.dumps(record) + "\nnot json\n", encoding="utf-8")
    seals, problems = ownerwords.load_seals(root)
    assert seals == () and len(problems) == 2 and "does not fit its words" in problems[0]
    with pytest.raises(ValueError):
        ownerwords.seal(root, "   ", at=clock())


def test_the_verbatim_line_may_run_over_several_lines():
    text = "---\norigin: owner\n---\nOwner's request, verbatim: first part\n  second part\n\n## Goal\nx\n"
    assert ownerwords.quoted_request(text) == "first part second part"
    assert ownerwords.quoted_request("# Title\n\nNo request here.\n") is None


@pytest.mark.parametrize("text,card,status", [
    (brief(), {}, "ok"),
    (brief("Make the upload retry five times, then show the error to the user."), {}, "drift"),
    (brief("Rewrite the whole storage layer in a new language."), {}, "unsealed"),
    ("# Goal\nRetry uploads.\n", {"origin": "owner"}, "missing"),
    ("# Goal\nRetry uploads.\n", {}, "none"),
])
def test_check_finds_changed_missing_and_unsealed_words(root, clock, text, card, status):
    seals = (sealed(root, clock),)
    found = ownerwords.check(text, card, seals)
    assert found.status == status
    if status == "drift":
        assert 'after "the upload retry" the sealed words say "twice," where the brief says "five times,"' in found.reason


def test_a_named_fingerprint_must_be_sealed_and_must_fit_the_line(root, clock):
    seal = sealed(root, clock)
    assert ownerwords.check(brief(), {"owner_words": seal.id}, (seal,)).status == "ok"
    other = ownerwords.fingerprint("something else")
    assert ownerwords.check(brief(), {"owner_words": other}, (seal,)).status == "unknown"
    # the line was changed but its fingerprint kept: the change still shows
    changed = brief("Make the upload retry once.")
    found = ownerwords.check(changed, {"owner_words": seal.id}, (seal,))
    assert found.status == "drift" and found.seal == seal.id
    assert ownerwords.check("# Goal\nx\n", {"owner_words": seal.id}, (seal,)).status == "missing"
    assert ownerwords.check(brief(), {"owner_words": "sha256:nothex"}, (seal,)).status == "unknown"


def test_with_no_seal_at_all_the_brief_cannot_be_checked():
    found = ownerwords.check(brief(), {}, ())
    assert found.status == "unsealed" and "has sealed none yet" in found.reason


def test_a_rendered_brief_names_the_fingerprint_of_the_owner_request(root, clock):
    fields = {"title": "Upload retry", "goal": "Retry uploads.", "why": "Uploads fail on bad networks.",
              "context": "The upload client.", "acceptance": "- Tests pass.", "your_call": "naming",
              "ask_first": "new dependencies", "owner_request": REQUEST, "time_box_minutes": 30}
    text = render("executor", fields)
    front, _, _ = split_front_matter(text)
    assert front["owner_words"] == ownerwords.fingerprint(REQUEST) and front["origin"] == "owner"
    assert "Request check: met" in text  # the seat is asked for a verdict on the owner's words
    assert ownerwords.check(text, front, (sealed(root, clock),)).status == "ok"


@pytest.mark.parametrize("answer,review,verdict,source", [
    ("Done.\nRequest check: met - both retries and the message.\n", "", "met", "the answer"),
    ("Request check: partly - the message is not shown yet.\n", "", "partly", "the answer"),
    ("**Request check:** not met: only one retry.\n", "", "not met", "the answer"),
    ("Request check: met\n", "Request check: not met - the user sees no error.\n", "not met", "REQUEST_CHECK.md"),
    ("All good.\n", "", "missing", ""),
])
def test_the_screen_reads_the_seat_and_the_reviewer(answer, review, verdict, source):
    found = ownerwords.screen(brief(), {}, answer, review)
    assert (found.verdict, found.source) == (verdict, source)
    assert found.off_request == (verdict in ("partly", "not met"))


def test_a_brief_without_an_owner_request_is_not_screened():
    assert ownerwords.screen("# Goal\nTidy.\n", {}, "All good.\n").verdict == "n/a"


# -- settings --------------------------------------------------------------------------------------


@pytest.mark.parametrize("table,problem", [
    ({"owner_words": "maybe"}, "owner_words must be one of"),
    ({"request_screen": True}, "request_screen must be one of"),
])
def test_invalid_governor_settings(root, table, problem):
    config = write_config(root)
    with pytest.raises(ConfigError) as caught:
        governor_settings_from_table(table, config)
    assert any(problem in item for item in caught.value.problems)


@pytest.mark.parametrize("table,problem", [
    ({"reroute": "always"}, "reroute must be one of"),
    ({"reroute_on": ["failed"]}, "reroute_on must be a list of"),
    ({"max_reroutes": 0}, "max_reroutes must be a whole number"),
])
def test_invalid_routing_settings(table, problem):
    with pytest.raises(ConfigError) as caught:
        routing.policy_from_tables(table)
    assert any(problem in item for item in caught.value.problems)


def test_routing_defaults_copy_to_the_next_lane():
    policy = routing.policy_from_tables({})
    assert (policy.reroute, policy.reroute_on, policy.max_reroutes) == ("copy", ("declined", "punted"), 2)


# -- at every release ------------------------------------------------------------------------------


def test_a_brief_whose_owner_words_changed_on_the_way_is_held(root, clock, pueue):
    write_config(root, extra='[governor]\nowner_words = "hold"\n')  # set: every brief, sealed or not (D74)
    sealed(root, clock)
    pueue.add(1, folder=task_folder(root, "kept", brief(), "medium"), root=root)
    pueue.add(2, folder=task_folder(root, "changed", brief("Make the upload retry forever.", goal="Retry the big uploads."), "medium"), root=root)
    pueue.add(3, folder=task_folder(root, "lost", f"---\norigin: owner\n---\nRetry the small uploads.\n{TIME_BOX}\n", "medium"),
              root=root)
    pueue.add(4, folder=task_folder(root, "plain", f"Tidy the docs.\n{TIME_BOX}\n", "medium"), root=root)
    result = wired(root, clock, pueue).tick("run")
    assert result.decision(1).action == RELEASE  # one release per lane and pass, so 4 waits for its turn
    assert not any("owner-words" in r for r in result.decision(4).reasons)
    changed, lost = result.decision(2), result.decision(3)
    assert changed.action == HOLD and lost.action == HOLD
    assert any(r.startswith("owner-words [drift]: the owner's words were changed on the way") and "TASK.md" in r
               for r in changed.reasons)
    assert any(r.startswith("owner-words [missing]") for r in lost.reasons)
    assert pueue.tasks[2]["status"] == "Stashed" and pueue.tasks[3]["status"] == "Stashed"

    # the commander puts the owner's words back: the next tick releases it
    (root / "work" / "changed" / "TASK.md").write_text(brief(goal="Retry the big uploads."), encoding="utf-8")
    pueue.schedule()  # task 1 starts
    clock.advance(seconds=30)
    assert wired(root, clock, pueue).tick("run").decision(2).action == RELEASE


def test_note_mode_warns_and_off_mode_skips_the_check(root, clock, pueue):
    write_config(root, extra='[governor]\nowner_words = "note"\n')
    pueue.add(1, folder=task_folder(root, "unsealed", brief(), "medium"), root=root)
    decision = wired(root, clock, pueue).tick("shadow").decision(1)
    assert decision.action == RELEASE
    assert any("owner-words [unsealed]" in note for note in decision.notes)
    write_config(root, extra='[governor]\nowner_words = "off"\n')
    decision = wired(root, clock, pueue).tick("shadow").decision(1)
    assert decision.action == RELEASE and not any("owner-words" in note for note in decision.notes)


# -- rerouting a declined card ----------------------------------------------------------------


def reroute_setup(root, clock, extra="", answer="DECLINED (fit): another lane writes this voice better.\n",
                  label="scene", during=(), mode="run"):
    config = write_config(root, lanes=LANES, groups=GROUPS,
                          extra=CATEGORIES + '[routing]\nreroute = "copy"\n' + extra)
    sealed(root, clock)
    queue = CopyQueue(clock, {"agents": 2, "writers": 1})
    name = task_folder(root, "scene", brief(front="category: writing\n"), "medium")
    backdate(root / "work" / "scene", clock)
    queue.add(1, "Running", folder=name, started=clock(), label=label, root=root)
    gov = wired(root, clock, queue, config)
    gov.tick(mode)
    clock.advance(minutes=5)
    (root / "work" / "scene" / "REPORT.md").write_text(answer, encoding="utf-8")
    for item in during:  # work the run did before it declined
        (root / "work" / "scene" / item).write_text("half done\n", encoding="utf-8")
    on_clock(clock, root / "work" / "scene" / "REPORT.md")
    queue.finish(1)
    return gov, queue, config


def test_a_card_declined_before_any_work_is_copied_to_the_next_lane(root, clock):
    gov, queue, _ = reroute_setup(root, clock)
    result = gov.tick("run")
    [outcome] = result.outcomes
    assert outcome.failure_class == "declined" and outcome.reroute_lane == "claude"
    [args] = queue.adds
    assert args[args.index("--group") + 1] == "writers" and "scene-rr" in args and "--stashed" in args
    assert "--delay" not in args
    assert args[-1] == queue.tasks[1]["command"]  # the same command, so the same task folder and brief
    assert "rerouted task 1 as scene-rr in group writers" in outcome.notes[-1]
    assert queue.tasks[1]["status"] == "Done"  # the declined original is left as it is
    assert {call[0] for call in queue.calls} <= {"status", "log", "add", "enqueue", "parallel"}
    # one copy only: the outcome is handled once, also by a governor started again
    gov.tick("run")
    wired(root, clock, queue).tick("run")
    assert len(queue.adds) == 1


def test_shadow_only_says_where_it_would_reroute(root, clock):
    gov, queue, _ = reroute_setup(root, clock, mode="shadow")
    [outcome] = gov.tick("shadow").outcomes
    assert any(note.startswith("would reroute task 1 as scene-rr") for note in outcome.notes)
    assert not queue.adds


@pytest.mark.parametrize("case,expected", [
    ("work done", "the run changed 1 file in the task folder (src.py)"),
    ("rule conflict", "conflict between rules"),
    ("too many", "rerouted 2 times already"),
    ("suggest only", None),
])
def test_a_card_is_only_suggested_when_a_copy_could_do_harm(root, clock, case, expected):
    kwargs = {}
    if case == "work done":
        kwargs["during"] = ("src.py",)
    if case == "rule conflict":
        kwargs["answer"] = "DECLINED (rule-conflict): the brief asks for two opposite things.\n"
    if case == "too many":
        kwargs["label"] = "scene-rr2"
    if case == "suggest only":
        kwargs["extra"] = 'reroute_on = ["punted"]\n'
    gov, queue, _ = reroute_setup(root, clock, **kwargs)
    [outcome] = gov.tick("run").outcomes
    assert not queue.adds and not outcome.reroute_lane
    note = next(note for note in outcome.notes if note.startswith("reroute suggestion: lane claude"))
    assert (expected or "declined is not in [routing] reroute_on") in note


def test_a_hard_limit_decline_is_never_copied(root, clock):
    gov, queue, _ = reroute_setup(root, clock, answer="DECLINED (hard-limit): it asks for a credentials dump.\n")
    [outcome] = gov.tick("run").outcomes
    assert not queue.adds and any(note.startswith("not rerouted:") for note in outcome.notes)


def test_a_copy_is_held_like_any_task_when_its_brief_lost_the_owner_words(root, clock):
    gov, queue, config = reroute_setup(root, clock, extra='[governor]\nowner_words = "hold"\n')  # words that match no seal
    gov.tick("run")
    # the queue now shows the copy, stashed in the writers group; its brief was edited meanwhile
    queue.add(3, group="writers", folder="scene", label="scene-rr", root=root)
    (root / "work" / "scene" / "TASK.md").write_text(brief("Make the upload faster.", front="category: writing\n"),
                                                     encoding="utf-8")
    clock.advance(seconds=30)
    decision = wired(root, clock, queue, config).tick("run").decision(3)
    assert decision.action == HOLD and any(r.startswith("owner-words [") for r in decision.reasons)


def test_a_reroute_label_counts_its_copies():
    assert [routing.reroute_label(x) for x in ("job", "job-rr", "job-rr2", "7")] == ["job-rr", "job-rr2", "job-rr3", "7-rr"]
    assert [routing.reroute_depth(x) for x in ("job", "job-rq", "job-rr", "job-rr5")] == [0, 0, 1, 5]


# -- screening the result -----------------------------------------------------------------------


def screen_setup(root, clock, pueue, answer, extra=""):
    config = write_config(root, extra=extra)
    sealed(root, clock)
    pueue.add(1, "Running", folder=task_folder(root, "upload", brief(), "medium"), started=clock(), root=root)
    pueue.add(2, folder=task_folder(root, "release-notes", f"Write the release notes.\n{TIME_BOX}\n", "medium"),
              deps=[1], root=root)
    gov = wired(root, clock, pueue, config)
    gov.tick("run")
    clock.advance(minutes=5)
    (root / "work" / "upload" / "REPORT.md").write_text(answer, encoding="utf-8")
    on_clock(clock, root / "work" / "upload" / "REPORT.md")
    pueue.finish(1)
    return gov


def test_a_result_that_only_partly_meets_the_request_holds_the_work_after_it(root, clock, pueue):
    gov = screen_setup(root, clock, pueue, "Retries added.\nRequest check: partly - the error is not shown yet.\n")
    result = gov.tick("run")
    [outcome] = result.outcomes
    assert (outcome.decision, outcome.failure_class) == ("failed", "off-request")
    assert "Request check: partly (the error is not shown yet.)" in outcome.off_request
    waiting = result.decision(2)
    assert waiting.action == HOLD
    assert any(r.startswith("waits for task 1: its result does not meet the owner's request") for r in waiting.reasons)
    [recorded] = routing.load_history(root / ".trefoil").outcomes
    assert recorded.result == "failed"  # it does not count as a pass for the lane

    # a governor started again still holds it; a reviewer's verdict lets it go
    clock.advance(seconds=30)
    again = wired(root, clock, pueue)
    assert again.tick("run").decision(2).action == HOLD
    (root / "work" / "upload" / ownerwords.REQUEST_CHECK_FILE).write_text(
        "Request check: met - the error now shows after the second retry.\n", encoding="utf-8")
    clock.advance(seconds=30)
    result = again.tick("run")
    assert result.decision(2).action == RELEASE
    assert any("now says the result meets the owner's request" in note for note in result.notes)


@pytest.mark.parametrize("mode,answer,held", [
    ("hold", "Done.\nRequest check: met - both retries and the message.\n", False),
    ("hold", "Done, all good.\n", False),
    ("strict", "Done, all good.\n", True),
    ("note", "Request check: not met - one retry only.\n", False),
    ("off", "Request check: not met - one retry only.\n", False),
])
def test_request_screen_modes(root, clock, pueue, mode, answer, held):
    gov = screen_setup(root, clock, pueue, answer, extra=f'[governor]\nrequest_screen = "{mode}"\n')
    result = gov.tick("run")
    assert (result.decision(2).action == HOLD) == held
    assert bool(result.outcomes[0].off_request) == held


# -- the commands -----------------------------------------------------------------------------------


def test_seal_and_lint_commands(root, clock, tmp_path):
    from test_cli_gov import CONFIG, Cli

    (root / "trefoil.toml").write_text(CONFIG, encoding="utf-8")
    cli = Cli(root)
    code, out, _ = cli("seal", REQUEST, "--note", "from the chat")
    assert code == 0 and out.startswith(f"sealed {ownerwords.fingerprint(REQUEST)}")
    code, out, _ = cli("seal", REQUEST)
    assert code == 0 and out.startswith("already sealed")
    code, out, _ = cli("seal", "--list")
    assert code == 0 and "from the chat" in out and REQUEST in out
    changed = root / "changed.md"
    changed.write_text(brief("Make the upload retry three times, then show the error to the user."), encoding="utf-8")
    code, out, _ = cli("lint", str(changed))
    assert "OW01" in out and "drift" in out
    late = root / "late.md"
    late.write_text(f"# Upload retry\n\nOwner's request, verbatim: {REQUEST}\n", encoding="utf-8")
    code, out, _ = cli("lint", str(late))
    assert "OW02" in out and "late" in out
    code, _, err = cli("seal")
    assert code != 0 and "--list" in err
