"""The known-failure baseline of the test_report check: only new failures fail the gate."""

import shutil
from datetime import date
from pathlib import Path

import pytest

from trefoil import gatebaseline
from trefoil.cards import CardError, parse_card
from trefoil.exitcodes import EXIT_OK, EXIT_USAGE
from trefoil.gate import GateContext, evaluate

from conftest import card_text
from test_cli_gov import Cli

FIXTURES = Path(__file__).parent / "fixtures" / "junit"
TODAY = date(2026, 1, 20)
L7, L8, SHOP = ("tests.test_levels::test_level_07_loads", "tests.test_levels::test_level_08_loads",
                "tests.test_shop::test_prices_add_up")
BASELINE = f"""
[[known]]
id = "{L7}"
reason = "fixture data is broken; owner: content"
added = 2026-01-18

[[known]]
id = "{L8}"
reason = "fixture data is broken; owner: content"
added = "2026-01-18"

[[known]]
id = "{SHOP}"
reason = "price table is being reworked"
added = 2026-01-02
"""


def check(root, report, baseline=BASELINE, extra="", today=TODAY):
    shutil.copy(FIXTURES / report, root / "junit.xml")
    if baseline is not None:
        (root / "known.toml").write_text(baseline, encoding="utf-8")
    card = parse_card(card_text(done_when=f"- test_report: {{path: junit.xml, baseline: known.toml{extra}}}"))
    return evaluate(card.done_when, GateContext(root=root, today=today)).results[0]


def test_known_failures_do_not_fail_the_gate_and_are_counted(root):
    result = check(root, "three_known.xml")
    assert result.passed
    assert result.detail == (
        f"2 passed, 3 failed, 1 skipped; 3 known failure(s) still failing: {L7}, {L8}, {SHOP}; "
        f"stale, owner needed (in the baseline for more than 14 days): {SHOP} (added 2026-01-02)")
    assert result.description == ("test report junit.xml shows no failures outside the baseline known.toml "
                                  "and at least 1 passed")


def test_a_new_failure_fails_the_gate_and_fixed_entries_are_named(root):
    result = check(root, "one_new.xml", extra=", stale_days: 30")
    assert not result.passed
    assert result.detail == (
        "3 passed, 3 failed, 0 skipped; 1 new failure(s) not in the baseline: tests.test_levels::test_level_01_loads; "
        f"2 known failure(s) still failing: {L7}, {SHOP}; fixed, remove from baseline: {L8}")


def test_without_a_baseline_every_failure_fails_as_before(root):
    shutil.copy(FIXTURES / "three_known.xml", root / "junit.xml")
    card = parse_card(card_text(done_when="- test_report: junit.xml"))
    result = evaluate(card.done_when, GateContext(root=root)).results[0]
    assert not result.passed and result.detail == "2 passed, 3 failed, 1 skipped"


def test_a_baseline_never_hides_a_crash_or_a_timeout(root):
    result = check(root, "crash_and_timeout.xml")
    assert not result.passed
    assert result.detail.startswith(
        f"1 passed, 3 failed, 0 skipped; 2 error(s) or timeout(s), which a baseline never covers: {L7}, {L8}; "
        f"1 known failure(s) still failing: {SHOP}")


def test_a_baseline_never_hides_an_empty_missing_or_unreadable_report(root):
    (root / "known.toml").write_text(BASELINE, encoding="utf-8")
    card = parse_card(card_text(done_when="- test_report: {path: junit.xml, baseline: known.toml}"))
    ctx = GateContext(root=root, today=TODAY)
    assert evaluate(card.done_when, ctx).results[0].detail == "missing: junit.xml"
    (root / "junit.xml").write_text('<?xml version="1.0"?><testsuite name="s" tests="0"/>', encoding="utf-8")
    empty = evaluate(card.done_when, ctx).results[0]
    assert not empty.passed and empty.detail == "the report has no test cases"
    (root / "junit.xml").write_text("Traceback (most recent call last):", encoding="utf-8")
    broken = evaluate(card.done_when, ctx).results[0]
    assert not broken.passed and "not a readable JUnit XML report" in broken.detail


def test_min_passed_still_applies_and_known_tests_that_did_not_run_are_named(root):
    result = check(root, "three_known.xml", extra=", min_passed: 3")
    assert not result.passed and result.detail.endswith("needs at least 3 passed")
    extra_entry = BASELINE + '\n[[known]]\nid = "tests.test_shop::test_refund"\nreason = "refund flow is on hold"\nadded = 2026-01-19\n' \
        + '\n[[known]]\nid = "tests.test_gone::test_removed"\nreason = "module was removed"\nadded = 2026-01-19\n'
    result = check(root, "three_known.xml", baseline=extra_entry)
    assert result.passed  # a known test that was skipped or not run is not "fixed"
    assert "in the baseline but not run: tests.test_gone::test_removed, tests.test_shop::test_refund" in result.detail
    assert "fixed, remove from baseline" not in result.detail


@pytest.mark.parametrize("baseline, problem", [
    (None, "cannot read the baseline file"),
    ("[[known]\n", "is not valid TOML"),
    (f'[[known]]\nid = "{L7}"\nadded = 2026-01-18\n', f"entry 1 ({L7}) needs a reason"),
    (f'[[known]]\nid = "{L7}"\nreason = "  "\nadded = 2026-01-18\n', f"entry 1 ({L7}) needs a reason"),
    (f'[[known]]\nid = "{L7}"\nreason = "broken data"\n', f"entry 1 ({L7}) needs an added date (YYYY-MM-DD)"),
    (f'[[known]]\nid = "{L7}"\nreason = "broken data"\nadded = "last week"\n', "needs an added date (YYYY-MM-DD)"),
    (f'[[known]]\nid = "{L7}"\nreason = "broken data"\nadded = 2026-02-01\n', "has an added date in the future (2026-02-01)"),
    ('[[known]]\nreason = "broken data"\nadded = 2026-01-18\n', "entry 1 needs an id"),
    (f'[[known]]\nid = "{L7}"\nreason = "a"\nadded = 2026-01-18\n[[known]]\nid = "{L7}"\nreason = "b"\nadded = 2026-01-18\n',
     f"entry 2 ({L7}) is listed twice"),
    (f'[[known]]\nid = "{L7}"\nreason = "a"\nadded = 2026-01-18\nowner = "nobody"\n', "has the unknown key 'owner'"),
    ('ignore = ["everything"]\n', "unknown key 'ignore'"),
])
def test_a_baseline_that_cannot_be_used_fails_the_check(root, baseline, problem):
    result = check(root, "three_known.xml", baseline=baseline)
    assert not result.passed
    assert result.detail.startswith("baseline known.toml cannot be used: ") and problem in result.detail


def test_the_card_validates_baseline_and_stale_days():
    for done_when, problem in (
        ("- test_report: {path: junit.xml, baseline: ''}", "baseline must be the path of a baseline file"),
        ("- test_report: {path: junit.xml, stale_days: 7}", "stale_days needs a baseline"),
        ("- test_report: {path: junit.xml, baseline: known.toml, stale_days: 0}", "stale_days must be a whole number of 1 or more"),
    ):
        with pytest.raises(CardError) as excinfo:
            parse_card(card_text(done_when=done_when))
        assert problem in str(excinfo.value)


def test_gate_baseline_writes_a_starter_that_needs_reasons_before_it_is_usable(root):
    (root / "trefoil.toml").write_text("[lanes.codex]\nmax_parallel = 1\n", encoding="utf-8")
    cli = Cli(root)  # its clock says 2026-01-05
    source = str(FIXTURES / "three_known.xml")
    code, out, err = cli("gate", "baseline", "--from", source)
    assert code == EXIT_OK and "write a reason for every entry" in err
    assert out.count("[[known]]") == 3 and f'id = "{L7}"' in out and 'reason = ""' in out and "added = 2026-01-05" in out
    target = root / "qa" / "known.toml"
    code, out, err = cli("gate", "baseline", "--from", source, "--out", str(target))
    assert code == EXIT_OK and out == "" and "baseline with 3 known failure(s) written to" in err
    with pytest.raises(gatebaseline.BaselineError) as excinfo:
        gatebaseline.load(target, TODAY)
    assert len(excinfo.value.problems) == 3 and "needs a reason" in excinfo.value.problems[0]

    code, _, err = cli("gate", "baseline", "--from", source, "--out", str(target), "--reason", "bad data")
    assert code == EXIT_USAGE and "it is not overwritten" in err  # an edited baseline is never replaced
    filled = root / "qa" / "filled.toml"
    code, _, err = cli("gate", "baseline", "--from", source, "--out", str(filled), "--reason", 'bad "level" data')
    assert code == EXIT_OK and "write a reason" not in err
    assert [(item.id, item.reason, item.added) for item in gatebaseline.load(filled, TODAY)] == [
        (L7, 'bad "level" data', date(2026, 1, 5)), (L8, 'bad "level" data', date(2026, 1, 5)),
        (SHOP, 'bad "level" data', date(2026, 1, 5))]


def test_gate_baseline_leaves_out_crashes_and_refuses_reports_without_tests(root):
    (root / "trefoil.toml").write_text("[lanes.codex]\nmax_parallel = 1\n", encoding="utf-8")
    cli = Cli(root)
    code, out, err = cli("gate", "baseline", "--from", str(FIXTURES / "crash_and_timeout.xml"), "--reason", "known")
    assert code == EXIT_OK and out.count("[[known]]") == 1 and SHOP in out
    assert "2 test(s) with an error or a timeout were left out: a baseline never covers them" in err
    empty = root / "empty.xml"
    empty.write_text('<?xml version="1.0"?><testsuite name="s" tests="0"/>', encoding="utf-8")
    code, _, err = cli("gate", "baseline", "--from", str(empty))
    assert code == EXIT_USAGE and "has no test cases" in err
    code, _, err = cli("gate", "baseline", "--from", str(root / "missing.xml"))
    assert code == EXIT_USAGE and "cannot read" in err
    (root / "junk.xml").write_text("not xml", encoding="utf-8")
    code, _, err = cli("gate", "baseline", "--from", str(root / "junk.xml"))
    assert code == EXIT_USAGE and "not a readable JUnit XML report" in err
