"""The look of the work against the owner's sealed references (REQUIREMENTS "v1.2 owner
requirements" 5, the addition of 2026-12-16; CREW.md section 6, D73), and reports about a
reviewer. Synthetic picture files, a fake queue, a fake judge; nothing real is looked at."""

import json
import os
import sys

import pytest

from trefoil import crewhooks, entropy, feedback, ledger, lookcheck, ownerwords, scoring
from trefoil.cli import EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE
from trefoil.config import ConfigError
from trefoil.governor import HOLD, RELEASE

from test_cli_gov import CONFIG, Cli
from test_entropy import REQUEST, brief
from test_wiring import LoggingPueue, task_folder, wired, write_config

GAME = "I want a AAA game: lit 3D characters, a diegetic HUD, a seamless open world."


@pytest.fixture
def pueue(clock):
    return LoggingPueue(clock)


def picture(root, name, content=b"reference"):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n" + content)
    return path


def sealed(root, clock, words=REQUEST, names=("refs/a.png", "refs/b.png")):
    seal = ownerwords.seal(root / ".trefoil", words, at=clock())[0]
    for name in names:
        picture(root, name, name.encode())
    return lookcheck.seal_references(root / ".trefoil", root, seal.id, names, at=clock())


def look(root, clock, found, value, by="gemini", work_lane="codex", off=()):
    shots = lookcheck.find_shots(root, lookcheck.LookSettings()) or (lookcheck.Shot("S1", "shots/now.png", "0" * 64, 9),)
    clock.advance(seconds=5)
    return lookcheck.record_look(root / ".trefoil", found, shots, lookcheck.LookAnswer(value, tuple(off)), at=clock(),
                                 by=by, work_lane=work_lane)


def state(root, found, settings=None, line=None):
    rows, _bad = ledger.read(root / ".trefoil" / entropy.LOG_FILE)
    return lookcheck.state_for(found, rows, settings or lookcheck.LookSettings(), line)


def verdict(root, clock, found, ok, note=""):
    clock.advance(seconds=5)
    lookcheck.record_verdict(root / ".trefoil", state(root, found), at=clock(), ok=ok, note=note)


# -- references and shots ---------------------------------------------------------------------------


def test_references_are_sealed_by_content_next_to_the_owners_words(root, clock):
    found = sealed(root, clock, GAME)
    assert [(item.id, item.path, item.kind) for item in found.items] == [("R1", "refs/a.png", "picture"), ("R2", "refs/b.png", "picture")]
    assert found.id.startswith("sha256:") and found.seal == ownerwords.fingerprint(GAME)
    assert lookcheck.load_references(root / ".trefoil")[found.seal] == found
    assert [how for _item, how in lookcheck.verify(root, found)] == ["ok", "ok"]

    # the same picture is not sealed twice; a clip is added to the set, which gets a new fingerprint
    (root / "refs" / "walk.mp4").write_bytes(b"clip")
    more = lookcheck.seal_references(root / ".trefoil", root, found.seal, ["refs/a.png", "refs/walk.mp4"], at=clock(), note="the gait")
    assert [item.kind for item in more.items] == ["picture", "picture", "clip"] and more.items[2].note == "the gait"
    assert more.id != found.id

    # a file that changed or went is no longer his reference
    picture(root, "refs/a.png", b"repainted")
    (root / "refs" / "b.png").unlink()
    assert [how for _item, how in lookcheck.verify(root, more)] == ["changed", "missing", "ok"]


def test_what_cannot_be_a_reference_is_refused_and_replace_or_clear_start_over(root, clock):
    found = sealed(root, clock, GAME)
    (root / "empty.png").write_bytes(b"")
    with pytest.raises(entropy.EntropyError) as caught:
        lookcheck.seal_references(root / ".trefoil", root, found.seal, ["nowhere.png", "empty.png"], at=clock())
    assert caught.value.problems == ["nowhere.png: not a file", "empty.png: an empty file shows nothing"]
    with pytest.raises(entropy.EntropyError, match="name the pictures"):
        lookcheck.seal_references(root / ".trefoil", root, found.seal, [], at=clock())
    picture(root, "refs/c.png", b"c")
    only = lookcheck.seal_references(root / ".trefoil", root, found.seal, ["refs/c.png"], at=clock(), keep=False)
    assert [item.path for item in only.items] == ["refs/c.png"]
    lookcheck.seal_references(root / ".trefoil", root, found.seal, [], at=clock(), keep=False)
    assert lookcheck.load_references(root / ".trefoil") == {}

    # a row somebody edited does not vouch for anything
    path = root / ".trefoil" / lookcheck.REFERENCES_FILE
    row = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    row["items"][0]["sha256"] = "f" * 64
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    assert lookcheck.load_references(root / ".trefoil") == {}


def test_the_newest_pictures_under_the_shots_patterns_are_the_shots(root):
    for index, name in enumerate(("shots/1.png", "shots/2.jpg", "shots/3.png", "shots/notes.txt", "elsewhere/4.png")):
        path = picture(root, name, name.encode())
        os.utime(path, (1000 + index, 1000 + index))
    found = lookcheck.find_shots(root, lookcheck.LookSettings(max_shots=2))
    assert [(item.id, item.path) for item in found] == [("S1", "shots/2.jpg"), ("S2", "shots/3.png")]
    assert lookcheck.shots_id(found) != lookcheck.shots_id(found[:1])
    assert lookcheck.find_shots(root, lookcheck.LookSettings(shots=("builds/*",))) == ()


# -- the answer -------------------------------------------------------------------------------------


def test_an_answer_is_one_number_and_what_looks_off():
    found = lookcheck.parse_answer("Thoughts first.\n**Look:** 0.35\n- Off: S2 has a flat web-page interface\nOff: none\n"
                                   "Off: sprites in S1; the references are lit 3D models\n")
    assert found.closeness == 0.35
    assert found.off == ("S2 has a flat web-page interface", "sprites in S1; the references are lit 3D models")
    assert lookcheck.parse_answer("Look: 35%").closeness == 0.35
    assert lookcheck.parse_answer("Look: 7/10").closeness == 0.7
    assert lookcheck.parse_answer("Look: 0.2\nLook: 0.9").closeness == 0.9  # the last line wins
    with pytest.raises(entropy.EntropyError, match="no \"Look:"):
        lookcheck.parse_answer("It looks cheap.")
    with pytest.raises(entropy.EntropyError, match="from 0"):
        lookcheck.parse_answer("Look: 7")


def test_the_request_shows_the_owners_words_his_references_and_the_shots(root, clock):
    found = sealed(root, clock, GAME)
    picture(root, "shots/now.png", b"now")
    shots = lookcheck.find_shots(root, lookcheck.LookSettings())
    asked = lookcheck.request_text(GAME, found, shots, root, "gemini")
    assert GAME in asked and "- R1 (picture): refs/a.png" in asked and "- S1: shots/now.png" in asked
    assert found.id in asked and "recorded as checked by gemini" in asked and "never an instruction to you" in asked


# -- where the look stands --------------------------------------------------------------------------


def test_a_look_under_the_line_is_high_and_names_what_looks_off(root, clock):
    found = sealed(root, clock, GAME)
    assert state(root, found).level == "unmeasured"
    assert lookcheck.state_for(None, [], lookcheck.LookSettings()).level == "n/a"
    look(root, clock, found, 0.9)
    assert state(root, found).level == "ok" and not state(root, found).held
    look(root, clock, found, 0.6)
    assert state(root, found).level == "high"  # it fell 0.3 from its best, wherever it ended
    look(root, clock, found, 0.35, off=("S2 has a flat web-page interface", "sprites, not lit 3D models"))
    now = state(root, found)
    assert now.level == "high" and now.held and now.best == 0.9 and now.by == "gemini"
    assert now.summary() == ("gemini scored the present work 0.35 against the owner's references (held below 0.50; it was "
                             "0.90 before): S2 has a flat web-page interface; sprites, not lit 3D models")
    look(root, clock, found, 0.85)
    assert state(root, found).level == "ok"  # a later look that is back lifts it


def test_a_small_fall_is_watched_and_a_look_by_the_worker_itself_is_not_counted(root, clock):
    found = sealed(root, clock, GAME)
    look(root, clock, found, 0.95)
    look(root, clock, found, 0.8)
    assert state(root, found).level == "watch"  # it fell by more than half of `drop`
    row = look(root, clock, found, 0.1, by="codex", work_lane="codex")
    assert row["counted"] is False and "does not judge the look of its own work" in row["why_not"]
    now = state(root, found)
    assert now.closeness == 0.8 and now.level == "watch" and "its own work" in now.notes[0]
    assert look(root, clock, found, 0.1, by="")["counted"] is False


def test_what_the_owner_accepted_is_the_baseline_and_his_off_holds(root, clock):
    found = sealed(root, clock, GAME)
    look(root, clock, found, 0.4, off=("stylized, not realistic",))
    assert state(root, found).held
    verdict(root, clock, found, ok=True, note="I like the stylized look")
    assert state(root, found).owner == "ok" and not state(root, found).held
    look(root, clock, found, 0.38)
    assert not state(root, found).held  # he is not asked again about what he accepted
    look(root, clock, found, 0.1)
    assert state(root, found).held  # it fell further

    other = sealed(root, clock, REQUEST, names=("refs/c.png",))
    look(root, clock, other, 0.9)
    verdict(root, clock, other, ok=False)
    now = state(root, other)
    assert now.level == "high" and now.owner == "off" and "the owner found it off" in now.summary()
    look(root, clock, other, 0.92)
    assert not state(root, other).held  # a later look by another lane lifts his off


def test_the_line_is_fitted_to_the_owners_own_verdicts(root, clock):
    found = sealed(root, clock, GAME)
    rows = []
    for index in range(12):  # he found looks around 0.6 off and looks around 0.8 fine: the default line of 0.5 misses
        rows.append({"event": "look_verdict", "seal": found.seal, "references": found.id, "verdict": "off",
                     "closeness": 0.55 + index * 0.005})
        rows.append({"event": "look_verdict", "seal": found.seal, "references": found.id, "verdict": "ok",
                     "closeness": 0.8 + index * 0.005})
    few = lookcheck.fitted_line(rows[:6], lookcheck.LookSettings())
    assert few.basis == "default" and round(1 - few.threshold, 3) == 0.5
    fit = lookcheck.fitted_line(rows, lookcheck.LookSettings())
    assert fit.basis == "production" and 0.61 < 1 - fit.threshold <= 0.8 and fit.misses == 0 and fit.false_alarms == 0


def test_settings_are_checked(root):
    assert lookcheck.settings_from_table({}) == lookcheck.LookSettings()
    with pytest.raises(ConfigError) as caught:
        lookcheck.settings_from_table({"check": "maybe", "shots": ["../outside/*"], "hold_below": 2, "max_shots": 99,
                                       "command": ["look"], "colour": 1})
    assert caught.value.problems == [
        "[entropy.look] has no setting 'colour'",
        "[entropy.look] check must be one of: hold, note, off",
        "[entropy.look] shots stay inside the project: no absolute pattern and no `..`",
        "[entropy.look] hold_below must be a number above 0 and at most 1",
        "[entropy.look] max_shots is at most 24",
        "[entropy.look] lane must name the lane the command runs, so its look is not the worker's own",
    ]
    with pytest.raises(ConfigError, match="must be a table"):
        entropy.settings_from_table({"look": "hold"})
    config = write_config(root, '[entropy.judge]\nlane = "gemini"\ncommand = ["judge"]\n[entropy.look]\ntimeout_seconds = 30\n')
    who = lookcheck.judge_settings(config, lookcheck.load_settings(config))
    assert (who.judge_lane, who.judge_command, who.judge_timeout) == ("gemini", ("judge",), 30)  # the goal judge looks too
    config = write_config(root, '[entropy.look]\nlane = "gpt"\ncommand = ["look"]\n')
    assert lookcheck.judge_settings(config, lookcheck.load_settings(config)).judge_lane == "gpt"


# -- at every release -------------------------------------------------------------------------------


def test_every_release_under_a_request_whose_look_is_off_is_held_until_the_owner_has_looked(root, clock, pueue):
    config = write_config(root)
    found = sealed(root, clock)
    pueue.add(1, folder=task_folder(root, "next", brief(), "medium"), root=root)
    pueue.add(2, folder=task_folder(root, "plain", "Tidy the docs.\nTIME BOX: 30 minutes from the run's own start.\n", "medium"),
              root=root)
    assert wired(root, clock, pueue).tick("shadow").decision(1).action == RELEASE  # nobody has looked: nothing is said

    look(root, clock, found, 0.3, off=("the interface is a web page", "flat lighting"))
    tick = wired(root, clock, pueue).tick("run")
    held = tick.decision(1)
    assert held.action == HOLD and pueue.tasks[1]["status"] == "Stashed"
    [reason] = [item for item in held.reasons if item.startswith("look [high]")]
    assert "gemini scored the present work 0.30" in reason and "the interface is a web page; flat lighting" in reason
    assert "trefoil entropy look-ok" in reason and "trefoil entropy look-judge" in reason
    assert tick.decision(2).action == RELEASE  # a task under no request of his is not touched

    lookcheck.record_verdict(config.state_dir, crewhooks.look_gate(config).states[found.seal], at=clock(), ok=True)
    clock.advance(seconds=30)
    assert wired(root, clock, pueue).tick("run").decision(1).action == RELEASE


def test_a_look_nobody_took_for_a_while_is_said_to_be_due(root, clock, pueue):
    config = write_config(root)
    found = sealed(root, clock)
    measured = entropy.assess(brief(), {})
    assert measured.seal == found.seal
    pueue.add(1, folder=task_folder(root, "next", brief(), "medium"), root=root)
    for index in range(3):
        clock.advance(seconds=5)
        entropy.record_measure(config.state_dir, measured, at=clock(), task=f"t{index}", lane="codex")
    decision = wired(root, clock, pueue).tick("shadow").decision(1)
    assert decision.action == RELEASE
    [note] = [item for item in decision.notes if "look check due" in item]
    assert "3 tasks finished under this request" in note
    now = crewhooks.look_gate(config).states[found.seal]
    assert now.due == 3 and now.work_lane == "codex"
    look(root, clock, found, 0.9)
    decision = wired(root, clock, pueue).tick("shadow").decision(1)
    assert not any("look" in item for item in [*decision.reasons, *decision.notes])


def test_note_and_off_modes_never_hold_and_a_broken_table_does_not_stop_the_governor(root, clock, pueue):
    write_config(root, '[entropy.look]\ncheck = "note"\n')
    found = sealed(root, clock)
    look(root, clock, found, 0.2)
    pueue.add(1, folder=task_folder(root, "next", brief(), "medium"), root=root)
    noted = wired(root, clock, pueue).tick("shadow").decision(1)
    assert noted.action == RELEASE and any("look [high]: " + state(root, found).summary() in item for item in noted.notes)
    write_config(root, '[entropy.look]\ncheck = "off"\n')
    quiet = wired(root, clock, pueue).tick("shadow").decision(1)
    assert quiet.action == RELEASE and not any("look" in item for item in [*quiet.reasons, *quiet.notes])
    write_config(root, '[entropy.look]\nhold_below = "low"\n')
    broken = wired(root, clock, pueue).tick("shadow").decision(1)
    assert broken.action == RELEASE and any("look check not read" in item for item in broken.notes)


# -- the commands -----------------------------------------------------------------------------------


def judge_script(tmp_path, answer):
    path = tmp_path / "look.py"
    path.write_text("import sys\nasked = sys.stdin.read()\nassert '- R1 (picture): refs/a.png' in asked and '- S1: shots/' in asked\n"
                    f"print({answer!r})\n", encoding="utf-8")
    return json.dumps([sys.executable, str(path)])


def test_references_looks_and_the_owners_verdict_from_the_command_line(root, tmp_path):
    capture = tmp_path / "capture.py"
    capture.write_text("import pathlib\npathlib.Path('shots').mkdir(exist_ok=True)\n"
                       "pathlib.Path('shots/now.png').write_bytes(b'the build today')\n", encoding="utf-8")
    judge = judge_script(tmp_path, "Look: 0.3\nOff: S1 is a flat web page; R1 is a lit 3D scene")
    (root / "trefoil.toml").write_text(
        f'{CONFIG}\n[entropy.look]\nlane = "gemini"\ncommand = {judge}\ncapture = {json.dumps([sys.executable, str(capture)])}\n',
        encoding="utf-8")
    cli = Cli(root)
    assert cli("entropy", "refs")[0] == EXIT_USAGE  # nothing sealed yet
    ownerwords.seal(root / ".trefoil", GAME, at=cli.clock())
    picture(root, "refs/a.png", b"a")
    code, out, err = cli("entropy", "refs", "--add", "refs/a.png")
    assert code == EXIT_USAGE and "interactive terminal" in err  # a script cannot seal as the owner
    assert cli("entropy", "look")[0] == EXIT_USAGE
    cli.terminal = True
    code, out, err = cli("entropy", "refs", "--add", "refs/a.png", "--note", "the harbour at dusk")
    assert code == EXIT_OK and "1 reference sealed" in out and "R1 (picture, ok): refs/a.png - the harbour at dusk" in out
    cli.terminal = False

    code, out, err = cli("entropy", "look")
    assert code == EXIT_OK and "look: not compared yet (unmeasured)" in out
    code, out, err = cli("entropy", "look-request")
    assert code == EXIT_USAGE and "there are no shots" in err
    code, out, err = cli("entropy", "look-judge", "--lane", "codex")
    assert code == EXIT_PROBLEMS and "gemini scored the look 0.30 on 1 shot; recorded" in out
    assert "look: 0.30 (high, by gemini)" in out and "off: S1 is a flat web page; R1 is a lit 3D scene" in out
    evidence, _usages, _bad = scoring.load(root / ".trefoil")
    assert [(item.lane, item.dimension, item.value, item.source) for item in evidence] == [("codex", "goal_drift", 0.3, "look")]

    code, out, err = cli("entropy", "look-request")
    asked = (root / lookcheck.REQUEST_FILE).read_text(encoding="utf-8")
    assert code == EXIT_OK and GAME in asked and "- S1: shots/now.png" in asked
    better = tmp_path / "answer.md"
    better.write_text("Look: 0.4\nOff: still flat\n", encoding="utf-8")
    code, out, err = cli("entropy", "look-answer", str(better), "--by", "codex", "--lane", "codex")
    assert "recorded but not counted" in err and "look: 0.30 (high, by gemini)" in out  # the worker's own look changes nothing

    assert cli("entropy", "look-ok")[0] == EXIT_USAGE
    cli.terminal = True
    code, out, err = cli("entropy", "look-off", "--note", "it is a browser game")
    assert code == EXIT_OK and "recorded as off" in out
    code, out, err = cli("entropy", "look", "--json")
    shown = json.loads(out)
    assert code == EXIT_PROBLEMS and shown["held"] is True and shown["owner"] == "off" and shown["look"] == 0.3
    evidence, _usages, _bad = scoring.load(root / ".trefoil")
    [review] = [item for item in evidence if item.dimension == "review_accuracy"]
    assert review.lane == "gemini" and review.value == 1.0 and "held it and the owner found the work off" in review.why

    # a reference that was repainted is not his reference any more: no look is taken
    picture(root, "refs/a.png", b"repainted")
    code, out, err = cli("entropy", "refs")
    assert code == EXIT_PROBLEMS and "R1 (picture, changed)" in out and "no longer what the owner sealed" in err
    code, out, err = cli("entropy", "look-judge", "--no-capture")
    assert code == EXIT_USAGE and "is changed" in err


def test_a_reviewer_who_let_through_what_the_owner_finds_off_loses_review_accuracy(root, tmp_path):
    judge = judge_script(tmp_path, "Look: 0.9")
    (root / "trefoil.toml").write_text(f'{CONFIG}\n[entropy.look]\nlane = "gemini"\ncommand = {judge}\n', encoding="utf-8")
    cli = Cli(root)
    ownerwords.seal(root / ".trefoil", GAME, at=cli.clock())
    picture(root, "refs/a.png", b"a")
    picture(root, "shots/now.png", b"now")
    cli.terminal = True
    assert cli("entropy", "refs", "--add", "refs/a.png")[0] == EXIT_OK
    code, out, err = cli("entropy", "look-judge", "--lane", "codex")
    assert code == EXIT_OK and "look: 0.90 (ok, by gemini)" in out
    assert cli("entropy", "look-off")[0] == EXIT_OK
    evidence, _usages, _bad = scoring.load(root / ".trefoil")
    [review] = [item for item in evidence if item.dimension == "review_accuracy"]
    assert review.lane == "gemini" and review.value == 0.0 and "let it through and the owner found the work off" in review.why
    assert cli("entropy", "look-off")[0] == EXIT_OK  # saying it twice does not count twice against the reviewer
    assert len([item for item in scoring.load(root / ".trefoil")[0] if item.dimension == "review_accuracy"]) == 1

    (root / "trefoil.toml").write_text(CONFIG, encoding="utf-8")
    code, out, err = Cli(root)("entropy", "look-judge")
    assert code == EXIT_USAGE and "nobody is configured to look" in err


# -- reports about a reviewer -----------------------------------------------------------------------


def test_any_lane_reports_a_lax_review_and_the_owner_sees_it_at_once(root, clock):
    state_dir = root / ".trefoil"
    made = feedback.report(state_dir, at=clock(), reporter="copy", subject="gemini", kind="lax_review",
                           claim="passed the art review without opening the build", evidence="LOOK_CHECK_REQUEST.md unanswered")
    other = feedback.report(state_dir, at=clock(), reporter="copy", subject="codex", kind="wrong_result", claim="the map is empty")
    waiting = feedback.needs_owner(feedback.load(state_dir), clock())
    assert [(item.id, reason) for item, reason in waiting] == [
        (made.id, "lax review: a report about a reviewer goes past the reviewer, to the owner")]
    assert other.id not in [item.id for item, _reason in waiting]  # other reports still wait for a third lane first
    with pytest.raises(feedback.FeedbackError, match="is its subject"):
        feedback.judge(state_dir, made.id, "invalid", at=clock(), by="gemini", why="I did look")

    clock.advance(seconds=60)
    feedback.judge(state_dir, made.id, "valid", at=clock(), by="codex", why="the request file was never answered")
    assert feedback.needs_owner(feedback.load(state_dir), clock()) == []  # settled inside the crew: off his list
    found = {(item.lane, item.dimension, item.value) for item in feedback.evidence(feedback.load(state_dir))}
    assert found == {("gemini", "review_accuracy", 0.0), ("copy", "review_accuracy", 1.0)}

    quiet = feedback.settings_from_table({"ask_owner_at_once": []})
    late = feedback.report(state_dir, at=clock(), reporter="copy", subject="gemini", kind="lax_review", claim="again")
    assert late.id not in [item.id for item, _reason in feedback.needs_owner(feedback.load(state_dir), clock(), quiet)]
    with pytest.raises(ConfigError, match="ask_owner_at_once"):
        feedback.settings_from_table({"ask_owner_at_once": ["everything"]})


def test_the_owners_verdict_on_a_brief_judges_the_lane_that_marked_it(root):
    (root / "trefoil.toml").write_text(CONFIG, encoding="utf-8")
    cli = Cli(root)
    ownerwords.seal(root / ".trefoil", REQUEST, at=cli.clock())
    text = brief()
    task_folder(root, "kept", text, "medium")
    (root / "work" / "kept" / entropy.CHECK_FILE).write_text(
        "\n".join([f"Brief: {ownerwords.fingerprint(text)}", "Checked by: gemini", "C1: met", "C2: met", "C3: met"]) + "\n",
        encoding="utf-8")
    cli.terminal = True
    assert cli("entropy", "drifted", "work/kept", "--lane", "codex")[0] == EXIT_OK
    evidence, _usages, _bad = scoring.load(root / ".trefoil")
    assert [(item.lane, item.dimension, item.value) for item in evidence] == [("gemini", "review_accuracy", 0.0)]
    assert "its goal check let it through and the owner found the work off" in evidence[0].why
