import pytest

from trefoil.cards import CardError, TaskCard, parse_card

from conftest import card_text

FULL_CARD = """---
goal: Add a retry to the upload client
lane: {name: codex, role: implementer}
task_type: bugfix
resource_class: gpu-heavy
quota:
  max_minutes: 20
  max_turns: 30
  window_policy: backfill
context: [architecture, "module:upload"]
done_when:
  - command: "python -m pytest -q"
  - command: {run: [python, -V], timeout_s: 5}
  - file_exists: docs/upload.md
  - file_matches: {path: CHANGELOG.md, contains: retry}
  - test_report: {path: build/junit.xml, min_passed: 3}
  - screenshot: shots/upload.png
  - diff_paths: {allowed: ["src/**", "tests/**"], base: main}
handoff_to: cards/review.md
---
Details for the agent.

More details.
"""


def test_full_card_parses_every_field():
    card = parse_card(FULL_CARD, source="cards/upload.md")
    assert card.goal == "Add a retry to the upload client"
    assert (card.lane, card.role, card.task_type) == ("codex", "implementer", "bugfix")
    assert card.resource_class == "gpu-heavy"
    assert (card.quota.max_minutes, card.quota.max_turns, card.quota.window_policy) == (20.0, 30, "backfill")
    assert card.context == ("architecture", "module:upload")
    assert [check.kind for check in card.done_when] == [
        "command", "command", "file_exists", "file_matches", "test_report", "screenshot", "diff_paths",
    ]
    assert card.done_when[1].spec == {"run": ["python", "-V"], "timeout_s": 5.0}
    assert card.done_when[4].spec == {"path": "build/junit.xml", "min_passed": 3}
    assert card.done_when[6].spec == {"allowed": ["src/**", "tests/**"], "base": "main"}
    assert card.handoff_to == "cards/review.md"
    assert card.body == "Details for the agent.\n\nMore details."
    assert card.source == "cards/upload.md"


def test_minimal_card_gets_defaults():
    card = parse_card(card_text())
    assert card.role is None
    assert card.task_type == "general"
    assert card.quota.window_policy == "normal"
    assert card.quota.max_minutes is None
    assert card.context == ()
    assert card.handoff_to is None


def test_card_round_trips_through_its_snapshot():
    card = parse_card(FULL_CARD, source="cards/upload.md")
    assert TaskCard.from_dict(card.to_dict()) == card


def test_windows_line_endings_and_bom_are_accepted():
    text = "﻿" + card_text(body="Body line.").replace("\n", "\r\n")
    card = parse_card(text)
    assert card.goal == "Do the thing"
    assert card.body == "Body line."


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("goal: x\n", "must start with YAML front matter"),
        ("---\n- a\n- b\n---\n", "must be a mapping"),
        ("---\ngoal: [unclosed\n---\n", "not valid YAML"),
        (card_text(goal="''"), "goal is required"),
        (card_text(lane="''"), "lane is required"),
        (card_text(resource_class="huge"), "resource_class is required and must be one of"),
        (card_text(extra="priority: high"), "priority must be an integer"),
        (card_text(extra="quota: {max_minutes: -1}"), "quota.max_minutes must be a positive number"),
        (card_text(extra="quota: {max_turns: 1.5}"), "quota.max_turns must be a positive whole number"),
        (card_text(extra="quota: {window_policy: later}"), "quota.window_policy must be one of"),
        (card_text(extra="quota: {minutes: 3}"), "quota has an unknown key 'minutes'"),
        (card_text(extra="context: 5"), "context must be a list"),
        (card_text(extra="handoff_to: 7"), "handoff_to must be the path"),
        (card_text(done_when="- lgtm: true"), "unknown check 'lgtm'"),
        (card_text(done_when="- command: ''"), "needs 'run'"),
        (card_text(done_when="- file_matches: {path: a.txt}"), "needs exactly one of"),
        (card_text(done_when="- file_matches: {path: a.txt, pattern: '('}"), "not a valid regular expression"),
        (card_text(done_when="- file_matches: {path: a.txt, sha256: abc}"), "sha256 must be 64 hexadecimal"),
        (card_text(done_when="- test_report: {path: r.xml, min_passed: 0}"), "min_passed must be"),
        (card_text(done_when="- diff_paths: {allowed: []}"), "needs 'allowed'"),
        (card_text(done_when="- diff_paths: {allowed: ['src/**'], base: '--output=x'}"), "base must be a git revision"),
        (card_text(done_when="- file_exists: {path: a.txt, mode: strict}"), "unknown keys: mode"),
        (card_text(done_when="- {file_exists: a.txt, screenshot: b.png}"), "single 'kind: value' entry"),
    ],
)
def test_invalid_cards_are_rejected_with_a_reason(text, expected):
    with pytest.raises(CardError) as caught:
        parse_card(text, source="bad.md")
    assert expected in str(caught.value)


def test_card_without_evidence_checks_is_rejected():
    text = "---\ngoal: x\nlane: claude\nresource_class: light\n---\n"
    with pytest.raises(CardError, match="needs at least one evidence check"):
        parse_card(text)
    with pytest.raises(CardError, match="needs at least one evidence check"):
        parse_card("---\ngoal: x\nlane: claude\nresource_class: light\ndone_when: []\n---\n")


def test_every_problem_is_reported_at_once():
    with pytest.raises(CardError) as caught:
        parse_card("---\nresource_class: nope\n---\n", source="bad.md")
    assert len(caught.value.problems) == 4  # goal, lane, resource_class, done_when


def test_conflicting_role_is_rejected():
    text = card_text(lane="{name: codex, role: implementer}", extra="role: reviewer")
    with pytest.raises(CardError, match="role is given twice"):
        parse_card(text)


def test_check_descriptions_are_readable():
    card = parse_card(FULL_CARD)
    descriptions = [check.describe() for check in card.done_when]
    assert descriptions[0] == "command exits 0: python -m pytest -q"
    assert descriptions[1] == "command exits 0: python -V"
    assert "at least 3 passed" in descriptions[4]
    assert descriptions[6] == "changes since main touch only: src/**, tests/**"
