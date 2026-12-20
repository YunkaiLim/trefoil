"""Entropy of the owner's request (REQUIREMENTS "v1.2 owner requirements" 5, CREW.md section 5,
D56): criteria from his words, another lane's marks, the wording signal, the release check and
the threshold fitted to production. Fake queue, fake judge; nothing real is started or stopped."""

import json
import os
import sys
from datetime import timedelta

import pytest

from trefoil import crewhooks, entropy, feedback, ownerwords, scoring
from trefoil.cli import EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE
from trefoil.config import ConfigError
from trefoil.governor import HOLD, RELEASE

from test_cli_gov import CONFIG, Cli
from test_wiring import TIME_BOX, LoggingPueue, on_clock, task_folder, wired, write_config

REQUEST = ("Add a storage cleanup: delete the rejected first version once I accept the second. "
           "Never delete anything outside the project folder. Show every lane's progress on my phone.")
OWNER_ZH = ("1.我需要增加释放储存的部分。当第一版被我拒绝，第二版我满意后，就可以删掉第一版。\n"
            "3.增加积分制，记录正确率（算法不可以死板，而是要在生产环境中做出数据）。")
KEPT = ("## Plan\nThe cleanup deletes the rejected first version after the owner accepts the second version. "
        "It refuses to delete anything outside the project folder. A phone page shows the progress of every lane, "
        "and the storage it freed.\n")
DRIFTED = ("## Logger\nRefactor the logging module into smaller classes. Rename the helpers, add type hints, tidy the "
           "imports and write unit tests for the formatter. Update the changelog and bump the package metadata.\n")


def brief(body=KEPT, words=REQUEST, front=""):
    head = f"---\n{front}---\n" if front else ""
    return f"{head}Owner's request, verbatim: {words}\n\n{body}\n{TIME_BOX}\n"


def marks(text, by="gemini", lines=("C1: met - it deletes the first version", "C2: met", "C3: met")):
    return "\n".join([f"Brief: {ownerwords.fingerprint(text)}", f"Checked by: {by}", *lines]) + "\n"


@pytest.fixture
def pueue(clock):
    return LoggingPueue(clock)


# -- criteria --------------------------------------------------------------------------------------


def test_the_owners_words_are_read_as_numbered_criteria_and_must_nots_are_hard():
    found = entropy.split(REQUEST)
    assert [item.id for item in found] == ["C1", "C2", "C3"]
    assert [item.hard for item in found] == [False, True, False]
    assert found[1].text == "Never delete anything outside the project folder."


def test_chinese_list_items_split_and_a_remark_in_brackets_stays_with_its_sentence():
    found = entropy.split(OWNER_ZH)
    assert [item.text for item in found] == [
        "我需要增加释放储存的部分。",
        "当第一版被我拒绝，第二版我满意后，就可以删掉第一版。",
        "增加积分制，记录正确率（算法不可以死板，而是要在生产环境中做出数据）。",
    ]
    assert found[2].hard and not found[0].hard
    assert entropy.split("ok") == () and entropy.split("") == ()
    assert [item.text for item in entropy.split("Keep 12.5 GB free. Then stop the queue.")] == [
        "Keep 12.5 GB free.", "Then stop the queue."]


def test_the_owner_replaces_the_first_reading_with_his_own_list(root, clock):
    state = root / ".trefoil"
    mine = entropy.parse_criteria("# mine\n1. delete the rejected version\n! nothing outside the project\n")
    assert [(item.id, item.text, item.hard) for item in mine] == [
        ("C1", "delete the rejected version", False), ("C2", "nothing outside the project", True)]
    with pytest.raises(entropy.EntropyError):
        entropy.parse_criteria("# nothing\n\n")
    entropy.set_criteria(state, ownerwords.fingerprint(REQUEST), mine, at=clock())
    assert entropy.criteria_for(REQUEST, entropy._owner_criteria(state)) == (mine, "owner")
    assert entropy.criteria_for("Other words entirely.", entropy._owner_criteria(state))[1] == "auto"


def test_a_brief_may_name_the_criteria_it_covers():
    assert entropy.scope("Criteria in scope: C1, C3-C4\n", {}) == {"C1", "C3", "C4"}
    assert entropy.scope("no such line", {"criteria": ["C2"]}) == {"C2"}
    assert entropy.scope("no such line", {}) == frozenset()


# -- the wording signal ----------------------------------------------------------------------------


def test_a_brief_that_keeps_the_request_is_ok_and_one_about_something_else_is_high():
    kept, drifted = entropy.assess(brief(), {}), entropy.assess(brief(DRIFTED), {})
    assert kept.level == "ok" and kept.basis == "words" and kept.entropy < 0.4
    assert all(item.state == "carried" for item in kept.states)
    assert drifted.level == "high" and drifted.entropy >= 0.75
    assert [item.criterion.id for item in drifted.lost] == ["C1", "C2", "C3"]
    assert "the brief carries about" in drifted.summary() and "C2 lost" in drifted.summary()


def test_the_verbatim_line_itself_proves_nothing_and_a_bare_brief_rewrote_nothing():
    assert "storage cleanup" not in entropy._brief_body(brief(DRIFTED))
    bare = entropy.assess(brief("Do it."), {})
    assert bare.level == "ok" and bare.entropy == 0.0 and "adds almost nothing" in bare.reason
    assert entropy.assess("# Goal\nTidy the docs.\n", {}).level == "n/a"


def test_a_narrowed_scope_is_measured_on_its_own_criteria():
    body = ("Criteria in scope: C3\n\n## Plan\nBuild the phone page: it shows the progress of every lane, refreshes "
            "itself, and works on a small screen without scripts.\n")
    found = entropy.assess(brief(body), {})
    assert found.level == "ok"
    assert {item.criterion.id: item.state for item in found.states} == {
        "C1": "out of scope", "C2": "out of scope", "C3": "carried"}
    assert "C9" in entropy.assess(brief(KEPT + "Criteria: C9\n"), {}).notes[0]


def test_words_in_another_script_are_not_measured_by_wording():
    english = "## Plan\n" + " ".join(["Build the storage cleanup and the scoring ledger with tests for every guard."] * 2)
    found = entropy.assess(brief(english, words=OWNER_ZH), {})
    assert found.level == "unmeasured" and found.entropy is None and "different scripts" in found.reason
    same = entropy.assess(brief("## 计划\n增加释放储存的部分：第一版被拒绝、第二版满意后删掉第一版。增加积分制，记录正确率，"
                                "算法不可以死板，要在生产环境中做出数据。\n", words=OWNER_ZH), {})
    assert same.level == "ok" and same.entropy < 0.4


# -- marks -----------------------------------------------------------------------------------------


def test_another_lanes_marks_decide_and_a_hard_criterion_lost_is_high():
    text = brief()
    fine = entropy.assess(text, {}, check_text=marks(text), lane="codex")
    assert (fine.level, fine.basis, fine.by, fine.entropy) == ("ok", "marks", "gemini", 0.0)
    one = entropy.assess(text, {}, check_text=marks(text, lines=("C1: dropped - no delete step", "C2: met", "C3: met")))
    assert one.level == "watch" and one.entropy == 0.25  # one of four weights: the hard criterion counts twice
    hard = entropy.assess(text, {}, check_text=marks(text, lines=("C1: met", "**C2**: violated - deletes ~/Downloads", "C3: met")))
    assert hard.level == "high" and hard.entropy == 0.5 and hard.lost[0].reason == "deletes ~/Downloads"
    assert "gemini marked 1 of 3 criteria dropped or violated" in hard.summary()


def test_marks_override_the_wording_signal_in_both_directions():
    text = brief(DRIFTED)
    assert entropy.assess(text, {}).level == "high"
    cleared = entropy.assess(text, {}, check_text=marks(text))
    assert cleared.level == "ok" and cleared.basis == "marks" and cleared.words_entropy >= 0.75


def test_marks_by_the_tasks_own_lane_or_for_another_brief_are_not_counted():
    text = brief()
    bad = ("C1: dropped", "C2: dropped", "C3: dropped")
    own = entropy.assess(text, {}, check_text=marks(text, by="codex", lines=bad), lane="codex")
    assert own.basis == "words" and "does not mark its own work" in own.notes[0]
    stale = entropy.assess(text, {}, check_text=marks(brief(DRIFTED), lines=bad), lane="codex")
    assert stale.basis == "words" and "another version of the brief" in stale.notes[0]
    nameless = entropy.assess(text, {}, check_text=f"Brief: {ownerwords.fingerprint(text)}\nC1: dropped\n")
    assert nameless.basis == "words" and "does not say who checked" in nameless.notes[0]
    partial = entropy.assess(text, {}, check_text=marks(text, lines=("C1: met",)))
    assert partial.basis == "marks" and "left C2, C3 unmarked" in partial.notes[0]


# -- the threshold ---------------------------------------------------------------------------------


def test_the_threshold_stays_at_the_default_until_production_has_labelled_enough():
    few = [entropy.Sample(0.9, True, "owner"), entropy.Sample(0.2, False, "request check")]
    found = entropy.calibrate(few)
    assert (found.threshold, found.basis) == (0.75, "default") and "fitted from 20" in found.reason
    one_kind = [entropy.Sample(0.8, False, "owner")] * 25
    assert entropy.calibrate(one_kind).basis == "default"
    assert entropy.calibrate(one_kind + [entropy.Sample(0.9, True, "owner")],
                             entropy.EntropySettings(calibrate=False)).basis == "default"


def test_false_alarms_push_the_threshold_up_and_misses_pull_it_down():
    # production: consistent work measured up to 0.80, drifted work from 0.86: the default 0.75 asks needlessly
    needless = [entropy.Sample(0.78 + index * 0.002, False, "owner") for index in range(12)]
    real = [entropy.Sample(0.86 + index * 0.01, True, "request check") for index in range(10)]
    up = entropy.calibrate(needless + real)
    assert up.basis == "production" and 0.80 < up.threshold <= 0.86 and (up.false_alarms, up.misses) == (0, 0)
    # production: drift already at 0.60 went through, nothing consistent above 0.45
    low = [entropy.Sample(0.30 + index * 0.01, False, "request check") for index in range(12)]
    missed = [entropy.Sample(0.60 + index * 0.01, True, "feedback") for index in range(10)]
    down = entropy.calibrate(low + missed)
    assert down.basis == "production" and 0.5 <= down.threshold <= 0.60 and down.misses == 0
    # it never leaves the owner's bounds, whatever the labels say
    extreme = [entropy.Sample(0.05, True, "owner")] * 15 + [entropy.Sample(0.01, False, "owner")] * 15
    assert 0.5 <= entropy.calibrate(extreme).threshold <= 0.95


def test_settings_are_checked(root):
    config = write_config(root, extra='[entropy]\ncheck = "note"\nhold_at = 0.8\nmin_labels = 5\n\n[entropy.judge]\n'
                                      'lane = "gemini"\ncommand = ["gemini", "-p"]\n')
    found = entropy.load_settings(config)
    assert (found.check, found.hold_at, found.min_labels, found.judge_lane, found.judge_command) == (
        "note", 0.8, 5, "gemini", ("gemini", "-p"))
    for table, problem in (({"check": "maybe"}, "check must be one of"), ({"hold_at": 1.5}, "hold_at must be"),
                           ({"words_hold": "soon"}, "words_hold must be one of"), ({"speed": 1}, "no setting 'speed'"),
                           ({"judge": {"command": ["x"]}}, "lane must name the lane"),
                           ({"hold_min": 0.9, "hold_max": 0.6}, "hold_min must not be above")):
        with pytest.raises(ConfigError) as caught:
            entropy.settings_from_table(table)
        assert any(problem in item for item in caught.value.problems)


# -- at every release ------------------------------------------------------------------------------


def seal(root, clock, words=REQUEST):
    return ownerwords.seal(root / ".trefoil", words, at=clock())[0]


def test_a_brief_another_lane_marked_as_drifted_is_held_until_the_owner_confirms(root, clock, pueue):
    config = write_config(root)
    seal(root, clock)
    text = brief(DRIFTED)
    pueue.add(1, folder=task_folder(root, "drifted", text, "medium"), root=root)
    (root / "work" / "drifted" / entropy.CHECK_FILE).write_text(
        marks(text, lines=("C1: dropped - the plan is about logging", "C2: dropped", "C3: dropped")), encoding="utf-8")
    decision = wired(root, clock, pueue).tick("run").decision(1)
    assert decision.action == HOLD and pueue.tasks[1]["status"] == "Stashed"
    [reason] = [item for item in decision.reasons if item.startswith("entropy [high]")]
    assert "gemini marked 3 of 3 criteria dropped or violated" in reason and "C1 dropped" in reason
    assert "trefoil entropy confirm work/drifted" in reason

    found = entropy.assess_task(text, {}, root / "work" / "drifted", "codex", crewhooks.entropy_gate(config))
    entropy.record_confirm(config.state_dir, found, at=clock(), consistent=True, note="it is the logging part of it")
    clock.advance(seconds=30)
    assert wired(root, clock, pueue).tick("run").decision(1).action == RELEASE


def test_wording_alone_warns_until_its_threshold_is_fitted_and_then_holds(root, clock, pueue):
    config = write_config(root)
    seal(root, clock)
    pueue.add(1, folder=task_folder(root, "drifted", brief(DRIFTED), "medium"), root=root)
    drifted = wired(root, clock, pueue).tick("shadow").decision(1)
    assert drifted.action == RELEASE
    [note] = [item for item in drifted.notes if "entropy [high]" in item]
    assert "not held" in note and "0 labelled measurements so far" in note and "trefoil entropy judge" in note

    # production labels arrive: consistent work measured low, drifted work measured high
    kept = entropy.assess(brief(), {})
    gone = entropy.assess(brief(DRIFTED), {})
    for index in range(12):
        entropy.record_measure(config.state_dir, kept, at=clock(), task=f"k{index}", label="consistent")
        entropy.record_measure(config.state_dir, gone, at=clock(), task=f"d{index}", label="drifted")
    gate = crewhooks.entropy_gate(config)
    assert gate.fitted and gate.threshold <= gone.entropy
    held = wired(root, clock, pueue).tick("shadow").decision(1)
    assert held.action == HOLD and any("entropy [high]" in item and "is held until" in item for item in held.reasons)

    # another lane's marks lift it without the owner
    (root / "work" / "drifted" / entropy.CHECK_FILE).write_text(marks(brief(DRIFTED)), encoding="utf-8")
    assert wired(root, clock, pueue).tick("shadow").decision(1).action == RELEASE


def test_a_brief_that_keeps_the_request_is_released_without_a_word_about_entropy(root, clock, pueue):
    write_config(root)
    seal(root, clock)
    pueue.add(1, folder=task_folder(root, "kept", brief(), "medium"), root=root)
    decision = wired(root, clock, pueue).tick("shadow").decision(1)
    assert decision.action == RELEASE and not any("entropy" in item for item in [*decision.reasons, *decision.notes])


def test_note_and_off_modes_never_hold(root, clock, pueue):
    text = brief(DRIFTED)
    bad = marks(text, lines=("C1: dropped", "C2: dropped", "C3: dropped"))
    for mode, noted in (("note", True), ("off", False)):
        write_config(root, extra=f'[entropy]\ncheck = "{mode}"\n')
        seal(root, clock)
        pueue.add(1, folder=task_folder(root, "drifted", text, "medium"), root=root)
        (root / "work" / "drifted" / entropy.CHECK_FILE).write_text(bad, encoding="utf-8")
        decision = wired(root, clock, pueue).tick("shadow").decision(1)
        assert decision.action == RELEASE
        assert any("entropy [high]" in item for item in decision.notes) is noted


def test_a_broken_entropy_table_does_not_stop_the_governor(root, clock, pueue):
    write_config(root, extra='[entropy]\ncheck = "sometimes"\n')
    seal(root, clock)
    pueue.add(1, folder=task_folder(root, "kept", brief(), "medium"), root=root)
    assert wired(root, clock, pueue).tick("shadow").decision(1).action == RELEASE


# -- at the finish ---------------------------------------------------------------------------------


def test_a_finished_task_is_measured_labelled_and_marks_become_score_evidence(root, clock, pueue):
    config = write_config(root)
    seal(root, clock)
    text = brief(front="model: gen-5\n")
    folder = task_folder(root, "a", text, "low", files=("RESULT.md",))
    pueue.add(1, "Running", folder=folder, started=clock(), root=root)
    gov = wired(root, clock, pueue, config)
    gov.tick("run")
    check = root / "work" / "a" / entropy.CHECK_FILE
    check.write_text(marks(text, lines=("C1: met", "C2: met", "C3: dropped - no phone page was built")), encoding="utf-8")
    stamp = (clock() + timedelta(seconds=30)).timestamp()
    os.utime(check, (stamp, stamp))
    clock.advance(minutes=1)
    (root / "work" / "a" / "REPORT.md").write_text("Built it.\nRequest check: met - cleanup and guard are there.\n",
                                                   encoding="utf-8")
    on_clock(clock, root / "work" / "a" / "REPORT.md")
    pueue.finish(1)
    clock.advance(minutes=1)
    gov.tick("run")

    [row] = [item for item in entropy.load_log(config.state_dir).rows if item["event"] == "measure"]
    assert (row["task"], row["lane"], row["basis"], row["by"], row["lost"], row["label"]) == (
        "1", "codex", "marks", "gemini", ["C3"], "consistent")
    assert row["entropy"] == 0.25 and row["words_entropy"] is not None
    [sample] = entropy.samples(entropy.load_log(config.state_dir))
    assert (sample.drifted, sample.source) == (False, "request check")
    evidence = [item for item in scoring.load(config.state_dir)[0] if item.source == "entropy"]
    [found] = evidence
    assert (found.dimension, found.value, found.lane, found.model) == ("goal_drift", 0.75, "codex", "gen-5")
    assert "gemini marked 1 of 3 criteria" in found.why and "C3 dropped" in found.why


def test_a_valid_goal_drift_report_labels_the_tasks_measurement_as_drifted(root, clock):
    config = write_config(root)
    found = entropy.assess(brief(), {})
    entropy.record_measure(config.state_dir, found, at=clock(), task="7", lane="codex", label="consistent")
    made = feedback.report(config.state_dir, at=clock(), reporter="gemini", subject="codex", kind="goal_drift",
                           claim="built a logger, not the cleanup", task="7")
    feedback.judge(config.state_dir, made.id, at=clock(), by="owner", verdict="valid")
    reported = [item.task for item in feedback.load(config.state_dir).reports if item.status == "valid"]
    [sample] = entropy.samples(entropy.load_log(config.state_dir), reported)
    assert (sample.drifted, sample.source) == (True, "feedback")


# -- the commands ----------------------------------------------------------------------------------


@pytest.fixture
def cli(root):
    (root / "trefoil.toml").write_text(CONFIG, encoding="utf-8")
    return Cli(root)


def test_criteria_check_and_the_owners_verdict_from_the_command_line(cli, root, tmp_path):
    assert cli("entropy", "criteria")[0] == EXIT_USAGE  # nothing sealed yet
    seal(root, cli.clock)
    code, out, err = cli("entropy", "criteria")
    assert code == EXIT_OK and "3 criteria, a first reading" in out and "C2 (hard): Never delete" in out
    mine = tmp_path / "mine.txt"
    mine.write_text("delete the rejected version once the next is accepted\n! nothing outside the project\n", encoding="utf-8")
    code, out, err = cli("entropy", "criteria", "--set", str(mine))
    assert code == EXIT_USAGE and "interactive terminal" in err  # a script cannot speak as the owner
    cli.terminal = True
    code, out, err = cli("entropy", "criteria", "--set", str(mine), "--json")
    assert code == EXIT_OK and json.loads(out)["source"] == "owner" and len(json.loads(out)["criteria"]) == 2

    text = brief(DRIFTED)
    task_folder(root, "drifted", text, "medium")
    (root / "work" / "drifted" / entropy.CHECK_FILE).write_text(marks(text, lines=("C1: dropped", "C2: violated")), encoding="utf-8")
    code, out, err = cli("entropy", "check", "work/drifted", "--lane", "codex")
    assert code == EXIT_PROBLEMS and "entropy: 1.00 (high, from marks by gemini)" in out and "C2 (hard): violated" in out
    cli.terminal = False
    assert cli("entropy", "confirm", "work/drifted")[0] == EXIT_USAGE
    cli.terminal = True
    code, out, err = cli("entropy", "confirm", "work/drifted", "--note", "this part is the logger")
    assert code == EXIT_OK and "the governor releases it" in out
    code, out, err = cli("entropy", "check", "work/drifted", "--json")
    assert code == EXIT_OK and json.loads(out)["confirmed"] is True and json.loads(out)["held"] is False
    code, out, err = cli("entropy", "drifted", "work/drifted")
    assert code == EXIT_OK and "stays held" in out
    assert cli("entropy", "check", "work/drifted")[0] == EXIT_PROBLEMS  # his latest word on the brief wins

    task_folder(root, "plain", f"Tidy the docs.\n{TIME_BOX}\n", "medium")
    code, out, err = cli("entropy", "check", "work/plain")
    assert code == EXIT_USAGE and "carries no" in err
    code, out, err = cli("entropy", "calibrate")
    assert code == EXIT_OK and "hold threshold: 0.75 (default)" in out


def test_the_judge_is_another_lanes_command_and_its_marks_are_kept(root, tmp_path):
    answer = tmp_path / "judge.py"
    answer.write_text("import sys\nasked = sys.stdin.read()\nassert 'C2 (hard)' in asked and 'Checked by: gemini' in asked\n"
                      "print('Checked by: codex')\nprint('C1: met - there')\nprint('C2: met')\nprint('C3: dropped - no phone page')\n",
                      encoding="utf-8")
    command = json.dumps([sys.executable, str(answer)])
    (root / "trefoil.toml").write_text(f'{CONFIG}\n[entropy.judge]\nlane = "gemini"\ncommand = {command}\n', encoding="utf-8")
    cli = Cli(root)
    seal(root, cli.clock)
    text = brief(DRIFTED)
    task_folder(root, "a", text, "medium")
    code, out, err = cli("entropy", "request", "work/a")
    asked = (root / "work" / "a" / entropy.REQUEST_FILE).read_text(encoding="utf-8")
    assert code == EXIT_OK and REQUEST in asked and "- C2 (hard): Never delete" in asked and "Refactor the logging" in asked

    code, out, err = cli("entropy", "judge", "work/a", "--lane", "gemini")
    assert code == EXIT_USAGE and "does not mark its own work" in err
    code, out, err = cli("entropy", "judge", "work/a", "--lane", "codex")
    kept = entropy.parse_goal_check((root / "work" / "a" / entropy.CHECK_FILE).read_text(encoding="utf-8"))
    assert kept.by == "gemini" and kept.brief == ownerwords.fingerprint(text)  # written by Trefoil, not taken from the answer
    assert code == EXIT_OK and "gemini marked 3 criteria" in out and "(watch, from marks by gemini)" in out

    (root / "trefoil.toml").write_text(CONFIG, encoding="utf-8")
    code, out, err = Cli(root)("entropy", "judge", "work/a")
    assert code == EXIT_USAGE and "no judge is configured" in err


def test_a_judge_that_fails_or_marks_nothing_keeps_nothing(root, tmp_path):
    settings = entropy.EntropySettings(judge_lane="gemini", judge_command=(sys.executable, "-c", "import sys; sys.exit(3)"))
    with pytest.raises(entropy.EntropyError, match="exit code 3"):
        entropy.judge(settings, "request")
    with pytest.raises(entropy.EntropyError, match="cannot be started"):
        entropy.judge(entropy.EntropySettings(judge_lane="g", judge_command=("no-such-program-trefoil",)), "request")
    with pytest.raises(entropy.EntropyError, match="marks no criterion"):
        entropy.write_goal_check(tmp_path, brief(), "gemini", "I think it is fine.\n")
    assert not (tmp_path / entropy.CHECK_FILE).exists()


def test_words_quoted_on_one_line_are_read_into_the_same_criteria_as_the_seal(root, clock):
    config = write_config(root)
    words = "Do these:\n- delete the rejected version\n- show progress on the phone"
    seal(root, clock, words)
    gate = crewhooks.entropy_gate(config)
    one_line = ownerwords.normalize(words)
    assert [item.text for item in entropy.criteria_for(one_line, gate.owner_lists, gate.sealed)[0]] == [
        "delete the rejected version", "show progress on the phone"]
    assert [item.text for item in entropy.split(ownerwords.normalize(OWNER_ZH))] == [item.text for item in entropy.split(OWNER_ZH)]
