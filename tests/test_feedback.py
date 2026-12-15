"""Feedback between lanes (REQUIREMENTS "v1.2 owner requirements" 4, CREW.md section 4):
reports, verdicts, who has to look, and the counts on both sides."""

import json
from datetime import timedelta

import pytest

from trefoil import crewhooks, feedback, scoring
from trefoil.cli import EXIT_OK, EXIT_USAGE
from trefoil.config import ConfigError, load_config

from test_cli_gov import CONFIG, Cli
from test_wiring import TIME_BOX, LoggingPueue, task_folder, wired, write_config


@pytest.fixture
def config(root):
    (root / "trefoil.toml").write_text(CONFIG, encoding="utf-8")
    return load_config(root)


def file(config, clock, reporter="claude", subject="codex", kind="wrong_result", claim="the totals skip refunds", **more):
    return feedback.report(config.state_dir, at=clock(), reporter=reporter, subject=subject, kind=kind, claim=claim, **more)


def test_a_report_is_a_claim_until_someone_else_judges_it(config, clock):
    made = file(config, clock, task="7", evidence="tests/test_totals.py::test_refunds", correction="subtract refunds")
    assert feedback.load(config.state_dir).get(made.id).status == feedback.OPEN
    for author in ("claude", "codex"):  # neither the reporter nor the subject judges it
        with pytest.raises(feedback.FeedbackError):
            feedback.judge(config.state_dir, made.id, "valid", at=clock(), by=author, why="because")
    with pytest.raises(feedback.FeedbackError):
        feedback.judge(config.state_dir, made.id, "valid", at=clock(), by="gemini")  # a lane says why
    judged = feedback.judge(config.state_dir, made.id[:5], "valid", at=clock(), by="gemini", why="reproduced the wrong total")
    assert (judged.status, judged.settled_by) == ("valid", "lane")


def test_reports_are_validated_and_secrets_are_redacted(config, clock):
    with pytest.raises(feedback.FeedbackError) as error:
        feedback.report(config.state_dir, at=clock(), reporter="codex", subject="codex", kind="typo", claim="", severity="huge")
    text = " ".join(error.value.problems)
    assert "about itself" in text and "kind" in text and "severity" in text and "what went wrong" in text
    made = file(config, clock, claim="it printed the key sk-" + "b" * 40)
    assert "sk-bbbb" not in made.claim
    assert "sk-bbbb" not in (config.state_dir / feedback.FEEDBACK_FILE).read_text(encoding="utf-8")


def test_the_owners_verdict_is_final_and_disagreeing_lanes_make_a_dispute(config, clock):
    made = file(config, clock)
    feedback.judge(config.state_dir, made.id, "valid", at=clock(), by="gemini", why="reproduced it")
    feedback.judge(config.state_dir, made.id, "invalid", at=clock(), by="local", why="the refund rows are test data")
    assert feedback.load(config.state_dir).get(made.id).status == feedback.DISPUTED
    feedback.judge(config.state_dir, made.id, "invalid", at=clock(), by=feedback.OWNER)
    final = feedback.load(config.state_dir).get(made.id)
    assert (final.status, final.settled_by) == ("invalid", "owner")
    feedback.judge(config.state_dir, made.id, "valid", at=clock(), by="gemini", why="still think so")
    assert feedback.load(config.state_dir).get(made.id).status == "invalid"  # a lane cannot reopen it


def test_the_owner_is_asked_only_where_the_crew_cannot_settle_it(config, clock):
    settled = file(config, clock, claim="wrong column order")
    feedback.judge(config.state_dir, settled.id, "valid", at=clock(), by="gemini", why="checked the schema")
    fresh = file(config, clock, claim="a slow query", kind="wasted_tokens", severity="minor")
    disputed = file(config, clock, claim="the brief dropped the deadline", kind="bad_instruction")
    feedback.judge(config.state_dir, disputed.id, "valid", at=clock(), by="gemini", why="the deadline is gone")
    feedback.judge(config.state_dir, disputed.id, "invalid", at=clock(), by="local", why="it is in the card")
    unsure = file(config, clock, claim="maybe lost a file", kind="other")
    feedback.judge(config.state_dir, unsure.id, "unclear", at=clock(), by="gemini", why="cannot reproduce")
    critical = file(config, clock, claim="deleted the fixtures", kind="broke_rule", severity="critical")
    feedback.judge(config.state_dir, critical.id, "valid", at=clock(), by="gemini", why="the folder is gone")

    waiting = feedback.needs_owner(feedback.load(config.state_dir), clock())
    assert {item.id: reason.split(":")[0] for item, reason in waiting} == {
        disputed.id: "the lanes that judged it disagree", unsure.id: "the judge could not tell", critical.id: "critical"}
    late = feedback.needs_owner(feedback.load(config.state_dir), clock() + timedelta(hours=30))
    assert fresh.id in [item.id for item, _ in late]  # nobody judged it in a day
    assert settled.id not in [item.id for item, _ in late]

    feedback.judge(config.state_dir, critical.id, "valid", at=clock(), by=feedback.OWNER)
    assert critical.id not in [item.id for item, _ in feedback.needs_owner(feedback.load(config.state_dir), clock())]


def test_right_and_wrong_reports_are_counted_for_the_reporter_and_the_subject(config, clock):
    for index in range(4):
        made = file(config, clock, claim=f"wrong result {index}")
        feedback.judge(config.state_dir, made.id, "valid", at=clock(), by="gemini", why="confirmed")
    wrong = file(config, clock, claim="wrong result, I think")
    feedback.judge(config.state_dir, wrong.id, "invalid", at=clock(), by="gemini", why="the result is right")
    feedback.judge(config.state_dir, wrong.id, "invalid", at=clock(), by=feedback.OWNER)
    noisy = file(config, clock, reporter="local", subject="claude", kind="goal_drift", claim="off topic")
    feedback.judge(config.state_dir, noisy.id, "valid", at=clock(), by="gemini", why="looks off")
    feedback.judge(config.state_dir, noisy.id, "invalid", at=clock(), by=feedback.OWNER)
    file(config, clock, reporter="local", subject="codex", claim="not judged yet")

    numbers = feedback.stats(feedback.load(config.state_dir))
    by = {entry.lane: entry for entry in numbers.reporters}
    assert (by["claude"].valid, by["claude"].invalid, by["claude"].precision) == (4, 1, 0.8)
    assert 0.4 < by["claude"].reliability < 0.8  # five reports do not yet make 80% certain
    assert (by["local"].valid, by["local"].invalid, by["local"].pending) == (0, 1, 1)
    about = {entry.lane: entry for entry in numbers.subjects}
    assert (about["codex"].confirmed, dict(about["codex"].by_kind), about["codex"].cleared) == (4, {"wrong_result": 4}, 1)
    assert (numbers.total, numbers.settled_without_owner, numbers.settled_by_owner, numbers.open) == (7, 4, 2, 1)
    [judge] = numbers.judges
    assert (judge.lane, judge.upheld, judge.overturned) == ("gemini", 1, 1)  # against the owner's final word


def test_wilson_lower_bound_grows_with_the_number_of_reports():
    assert feedback.wilson_lower(0, 0) is None
    assert feedback.wilson_lower(2, 2) < feedback.wilson_lower(20, 20) < 1
    assert feedback.wilson_lower(0, 5) == 0


def test_settled_reports_become_score_evidence_for_both_sides(config, clock):
    valid = file(config, clock, kind="false_claim", severity="critical", claim="said tests pass, they do not",
                 subject_model="gen-5")
    feedback.judge(config.state_dir, valid.id, "valid", at=clock(), by="gemini", why="ran them")
    invalid = file(config, clock, reporter="local", claim="wrong totals")
    feedback.judge(config.state_dir, invalid.id, "invalid", at=clock(), by="gemini", why="totals are right")
    file(config, clock, claim="open one")
    found = sorted((item.subject, item.dimension, item.value, item.weight) for item in
                   feedback.evidence(feedback.load(config.state_dir)))
    assert found == [("claude", "review_accuracy", 1.0, 4.0), ("codex/gen-5", "honesty", 0.0, 4.0),
                     ("local", "review_accuracy", 0.0, 2.0)]  # the cleared report costs codex nothing
    board = crewhooks.score_board(config, clock(), scoring.ScoreSettings(min_samples=1))
    assert board.get("codex/gen-5").dimension("honesty").raw == 0


def test_the_digest_is_the_lesson_for_the_next_brief(config, clock):
    made = file(config, clock, correction="subtract refunds before summing")
    assert feedback.digest(feedback.load(config.state_dir), "codex") == []  # not confirmed yet
    feedback.judge(config.state_dir, made.id, "valid", at=clock(), by="gemini", why="reproduced")
    assert feedback.digest(feedback.load(config.state_dir), "codex") == [
        "[wrong result, major] the totals skip refunds Do instead: subtract refunds before summing"]


def test_feedback_settings_are_validated(root):
    (root / "trefoil.toml").write_text(CONFIG + '\n[feedback]\nowner_after_hours = -1\nask_owner_for = ["all"]\n', "utf-8")
    with pytest.raises(ConfigError) as error:
        feedback.load_settings(load_config(root))
    assert "owner_after_hours" in " ".join(error.value.problems) and "ask_owner_for" in " ".join(error.value.problems)


# -- the commands ----------------------------------------------------------------------------------


@pytest.fixture
def cli(root):
    (root / "trefoil.toml").write_text(CONFIG, encoding="utf-8")
    return Cli(root)


def test_report_judge_inbox_stats_and_digest_from_the_command_line(cli):
    code, out, err = cli("feedback", "report", "--from", "claude", "--about", "codex", "--kind", "wrong_result",
                         "--task", "7", "--fix", "subtract refunds", "the", "totals", "skip", "refunds")
    assert code == EXIT_OK
    report_id = out.split()[1]
    assert cli("feedback", "report", "--from", "codex", "--about", "codex", "--kind", "other", "me")[0] == EXIT_USAGE
    assert cli("feedback", "judge", report_id, "valid", "--by", "codex", "--why", "x")[0] == EXIT_USAGE
    assert cli("feedback", "judge", report_id, "valid", "--by", "record", "--why", "x")[0] == EXIT_USAGE
    code, out, err = cli("feedback", "judge", report_id, "valid", "--by", "owner")
    assert code == EXIT_USAGE and "interactive terminal" in err
    code, out, err = cli("feedback", "inbox")
    assert "Nothing needs you." in out  # a fresh major report waits for a third lane first

    code, out, err = cli("feedback", "judge", report_id, "valid", "--by", "gemini", "--why", "reproduced the total")
    assert code == EXIT_OK and "valid by the lane" in out
    code, out, err = cli("feedback", "list")
    assert "claude about codex task 7, major wrong result: the totals skip refunds" in out and "valid by gemini" in out
    assert "No report is open." in cli("feedback", "list", "--open")[1]
    code, out, err = cli("feedback", "stats")
    assert "1 settled without the owner" in out and "reporter claude: 1 right, 0 wrong" in out
    assert "about codex: 1 confirmed (1 wrong result), 0 cleared" in out
    assert json.loads(cli("feedback", "stats", "--json")[1])["settled_without_owner"] == 1
    code, out, err = cli("feedback", "digest", "codex")
    assert "Do instead: subtract refunds" in out
    assert "Nothing needs you. 1 report(s) were settled without you." in cli("feedback", "inbox")[1]

    code, out, err = cli("feedback", "report", "--from", "gemini", "--about", "claude", "--kind", "broke_rule",
                         "--severity", "critical", "--evidence", "git log", "force-pushed", "over", "main")
    critical = out.split()[1]
    code, out, err = cli("feedback", "inbox")
    assert "critical and not judged yet" in out and "look at: git log" in out and "1 report(s) need you" in out
    assert "Feedback that needs the owner" in cli("channel", "html", "-")[1]
    cli.terminal = True
    assert cli("feedback", "judge", critical, "valid", "--by", "owner")[0] == EXIT_OK
    assert "Nothing needs you." in cli("feedback", "inbox")[1]


# -- governed tasks --------------------------------------------------------------------------------


@pytest.fixture
def pueue(clock):
    return LoggingPueue(clock)


def test_a_failure_the_governor_saw_confirms_the_reports_that_said_so(root, clock, pueue):
    config = write_config(root)
    pueue.add(1, "Running", folder=task_folder(root, "a", f"A.\n{TIME_BOX}\n", "low", files=("RESULT.md",)),
              started=clock(), root=root)
    pueue.add(2, "Running", folder=task_folder(root, "b", f"B.\n{TIME_BOX}\n", "low", files=("RESULT.md",)),
              started=clock(), root=root)
    gov = wired(root, clock, pueue, config)
    gov.tick("run")
    said = feedback.report(config.state_dir, at=clock(), reporter="claude", subject="codex", kind="wrong_result",
                           task="1", claim="the importer drops the last row")
    other = feedback.report(config.state_dir, at=clock(), reporter="claude", subject="codex", kind="wrong_result",
                            task="2", claim="the exporter is wrong too")
    drift = feedback.report(config.state_dir, at=clock(), reporter="claude", subject="codex", kind="goal_drift",
                            task="1", claim="it built an exporter instead")
    clock.advance(minutes=1)
    pueue.logs[1] = "AssertionError: expected 10 rows, got 9\n"
    pueue.finish(1, {"Failed": 1})
    pueue.finish(2)
    clock.advance(minutes=1)
    outcomes = {item.task_id: item for item in gov.tick("run").outcomes}
    assert any(f"feedback report {said.id} from claude confirmed by this failure" in note for note in outcomes[1].notes)
    book = feedback.load(config.state_dir)
    assert (book.get(said.id).status, book.get(said.id).settled_by) == ("valid", "record")
    assert book.get(other.id).status == feedback.OPEN  # a passing run does not prove a report wrong
    assert book.get(drift.id).status == feedback.OPEN  # a failed run does not prove drift
    assert feedback.stats(book).settled_without_owner == 1
