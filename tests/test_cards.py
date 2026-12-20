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


# -- v1.1 optional fields --------------------------------------------------

V11_EXTRA = """\
effort: xhigh
skills: [asset-review, " export-check "]
resources:
  - slot:engine
  - {lock: engine}
  - "ram_mb: 4000"
  - vram_mb: 6000.0
seat: executor
owner_authorization: The system under test is the user's own.
category: tooling
time_box_minutes: 45
rounds: 3
"""


def test_v11_fields_parse_normalize_and_round_trip():
    card = parse_card(card_text(extra=V11_EXTRA), source="cards/v11.md")
    assert card.effort == "xhigh" and card.seat == "executor"
    assert card.skills == ("asset-review", "export-check")
    assert card.resources == ("slot:engine", "lock:engine", "ram_mb:4000", "vram_mb:6000")
    assert card.owner_authorization == "The system under test is the user's own."
    assert (card.category, card.time_box_minutes, card.rounds) == ("tooling", 45, 3)
    assert TaskCard.from_dict(card.to_dict()) == card


def test_v11_fields_default_to_unset_and_old_snapshots_still_load():
    card = parse_card(card_text())
    assert (card.effort, card.seat, card.owner_authorization, card.category) == (None, None, None, None)
    assert (card.skills, card.resources, card.time_box_minutes, card.rounds) == ((), (), None, None)
    old = card.to_dict()
    for key in ("effort", "skills", "resources", "seat", "owner_authorization", "category", "time_box_minutes", "rounds"):
        del old[key]
    assert TaskCard.from_dict(old) == card


def test_every_bad_v11_field_is_reported_at_once():
    extra = """\
effort: huge
seat: pilot
skills: [ok, ""]
resources: [gpu, "slot:", "ram_mb:-1", "disk:5", "slot:a b", "lock:x", "lock:x", "vram_mb:10", "vram_mb:20"]
owner_authorization: ""
category: 5
time_box_minutes: 0
rounds: 1.5
"""
    with pytest.raises(CardError) as caught:
        parse_card(card_text(extra=extra), source="bad.md")
    problems = caught.value.problems
    expected = [
        "effort must be one of: low, medium, high, xhigh, max, ultra, persistent (got 'huge')",
        "seat must be one of: commander, executor, writer (got 'pilot')",
        "skills must be a list of names",
        "resources[1] 'gpu' is not 'kind:value' (kinds: slot, lock, ram_mb, vram_mb)",
        "resources[2] 'slot:' needs a slot name of letters, digits, '.', '_' or '-'",
        "resources[3] 'ram_mb:-1' needs a positive number of MB",
        "resources[4] 'disk:5' has an unknown kind 'disk' (kinds: slot, lock, ram_mb, vram_mb)",
        "resources[5] 'slot:a b' needs a slot name of letters, digits, '.', '_' or '-'",
        "resources[7] repeats lock:x",
        "resources[9] repeats vram_mb",
        "owner_authorization must be text",
        "category must be text",
        "time_box_minutes must be a positive whole number",
        "rounds must be a positive whole number",
    ]
    assert problems == expected


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ("efort: high", "unknown key 'efort'"),
        ("resources: slot:engine", "resources must be a list"),
        ("skills: [a, a]", "skills lists a more than once"),
        ("time_box_minutes: true", "time_box_minutes must be a positive whole number"),
        ("resources: [{ram_mb: true}]", "needs a positive number of MB"),
    ],
)
def test_v11_typos_and_wrong_shapes_are_errors(extra, expected):
    with pytest.raises(CardError) as caught:
        parse_card(card_text(extra=extra), source="bad.md")
    assert expected in str(caught.value)


def test_parse_resource_is_usable_on_its_own():
    from trefoil.cards import parse_resource

    assert parse_resource("slot:gpu-heavy") == ("slot", "gpu-heavy")
    assert parse_resource({"ram_mb": 1536.5}) == ("ram_mb", "1536.5")
    with pytest.raises(ValueError, match="unknown kind"):
        parse_resource("cpu:50")


def test_done_paths_lists_the_files_the_checks_need_and_skips_pinned_ones():
    from trefoil.cards import done_paths

    raw = [{"command": "python -m pytest -q"}, {"file_exists": "docs/upload.md"},
           {"file_matches": {"path": "CHANGELOG.md", "contains": "retry"}},
           {"file_matches": {"path": "vendor/lock.txt", "sha256": "0" * 64}},
           {"test_report": {"path": "build/junit.xml", "min_passed": 3}}, {"screenshot": "shots/upload.png"},
           {"diff_paths": ["src/**"]}, {"file_exists": "docs/upload.md"}, "not a check", {"file_exists": 3}]
    assert done_paths(raw) == ["docs/upload.md", "CHANGELOG.md", "build/junit.xml", "shots/upload.png"]
    assert done_paths(None) == [] and done_paths("docs/a.md") == []
