"""Brief lint: one passing brief, then one failing variation per rule. Synthetic briefs only."""

from __future__ import annotations

from pathlib import Path

import pytest

from trefoil import brieflint, seats
from trefoil.brieflint import RULES, LintIssue, errors, has_errors, lint, parse_brief, referenced_paths, render_issues
from trefoil.config import config_from_dict
from trefoil.seats import HardLimit, hard_limits_block, seats_from_tables

GOOD = """---
seat: executor
lane: codex
task_type: bugfix
time_box_minutes: 45
---
# Upload retry

## Goal
Uploads retry twice on a timeout before failing.

## Why
3 of 40 uploads in `logs/upload.log` failed with "timed out" after one attempt.

## Context
- Read first: `src/upload/client.py` and `docs/upload.md`.
- Don't push: the commander merges after review.

## Constraints
- Do exactly and only what is asked.
- Out of scope: the download client.

## Done when
- `uv run pytest tests/test_upload.py -q` exits 0
- `docs/upload.md` mentions the retry

## Your call
You decide: the backoff and the test design.
Ask first: public API changes, through `NEEDS_LEAD.md`.

## Time box
About 45 minutes from this run's start. At the box, write `DONE.txt` with `partial: <what is left>`.

## Report
Outcome first, then what changed, where, verified by (command and result) or not verified, risks, open questions.
"""
LISTING = ("logs/upload.log", "src/upload/client.py", "docs/upload.md", "tests/test_upload.py", "docs/facts.md")
POLICY = {"hard_limits": ["No content that sexualises minors.", {"name": "no-malware", "text": "No working malware."}]}


def found(text: str, listing=LISTING, config=None, **kwargs) -> set[tuple[str, str]]:
    return {(issue.id, issue.severity) for issue in lint(text, listing, config, **kwargs)}


def replace(old: str, new: str, text: str = GOOD) -> str:
    assert old in text, old
    return text.replace(old, new)


def in_context(lines: str, text: str = GOOD) -> str:
    """Add lines at the end of the Context section (text after the last section belongs to Report)."""
    return replace("- Don't push:", lines.strip("\n") + "\n- Don't push:", text)


def section(name: str, body: str, text: str = GOOD) -> str:
    """Replace the body of one ``## name`` section."""
    lines = text.split("\n")
    start = lines.index(f"## {name}")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    return "\n".join([*lines[: start + 1], body, "", *lines[end:]])


def test_the_good_brief_has_no_issues():
    assert lint(GOOD, LISTING) == []


def test_every_rule_is_documented_in_lint_md():
    text = (Path(__file__).resolve().parents[1] / "seats" / "LINT.md").read_text(encoding="utf-8")
    for rule in RULES:
        assert f"| {rule.id} | {rule.severity} |" in text, rule.id


# -- seat briefs rendered from the templates ---------------------------------------------------


def template_fields(**extra):
    base = dict(
        title="Add a retry to the upload client",
        goal="Uploads retry twice on a timeout before failing.",
        why="3 of 40 uploads failed with \"timed out\" after one attempt (`logs/upload.log`).",
        context="Read first: `src/upload/client.py`.",
        acceptance=["`uv run pytest tests/test_upload.py -q` exits 0", "`docs/upload.md` mentions the retry"],
        your_call="the backoff, the structure and the test design",
        time_box_minutes=45,
    )
    base.update(extra)
    return base


@pytest.mark.parametrize("seat, extra", [
    ("commander", {"owner_decides": "scope changes"}),
    ("executor", {"ask_first": "a public API change or a new dependency", "siblings": ["b-12"],
                  "owner_authorization": "The upload server is the owner's own test server."}),
    ("writer", {"kind": "copy", "facts": "`docs/facts.md`"}),
    ("writer", {"kind": "audit", "rules": "`docs/upload.md`"}),
    ("writer", {"kind": "creative", "persona": "a tired night guard"}),
    ("writer", {"kind": "design"}),
])
def test_rendered_seat_briefs_pass_lint_cleanly(seat, extra):
    config = seats_from_tables({"executor": "codex", "writer": "gemini", "commander": "claude"}, POLICY)
    values = template_fields(**extra)
    if "siblings" in values:
        values["context"] += " Sibling b-12 owns `docs/`."
    brief = seats.render(seat, values, config)
    assert lint(brief, LISTING, config) == []


# -- one variation per rule ------------------------------------------------------------------------


def test_bl01_front_matter():
    assert ("BL01", "error") in found(replace("lane: codex", "lane: [codex"))
    assert ("BL01", "error") in found(replace("seat: executor", "seat: reviewer"))
    assert ("BL01", "error") in found(replace("time_box_minutes: 45", "time_box_minutes: 0"))


def test_bl02_sections():
    assert ("BL02", "error") in found(section("Why", "").replace("## Why\n", ""))
    assert ("BL02", "warn") in found(section("Context", "").replace("## Context\n", "") + "\nDon't push.\n")


def test_bl03_hard_limits():
    config = seats_from_tables({}, POLICY)
    limits = config.hard_limits
    assert ("BL03", "error") in found(GOOD, config=config)
    assert found(GOOD + "\n" + hard_limits_block(limits), config=config) == set()
    stale = GOOD + "\n" + hard_limits_block((limits[0], HardLimit("no-malware", "No malware.")))
    messages = [issue.message for issue in lint(stale, LISTING, config)]
    assert any("leaves out: no-malware" in m for m in messages) and any("another policy version" in m for m in messages)


def test_bl05_done_items_must_be_checkable():
    text = section("Done when", "- the uploads work well\n- `uv run pytest -q` exits 0")
    issues = [issue for issue in lint(text, LISTING) if issue.id == "BL05"]
    assert len(issues) == 1 and "the uploads work well" in issues[0].message
    assert found(section("Done when", "- at least 3 retries logged\n- reference: `docs/upload.md`")) == set()


def test_bl06_score_targets():
    assert ("BL06", "error") in found(section("Done when", "- the UI scores 8.5/10 by the lead's eye"))


def test_bl07_time_box_relative_to_the_start():
    assert ("BL07", "error") in found(section("Time box", "Stop by 23:00 tonight. At the box, write partial."))
    assert ("BL07", "error") in found(section("Time box", "Finish before 2026-12-20. At the box, write partial."))
    assert ("BL07", "warn") in found(section("Time box", "About 45 minutes. At the box, write partial."))
    no_box = section("Time box", "").replace("## Time box\n", "").replace("time_box_minutes: 45\n", "")
    assert ("BL07", "error") in found(no_box)
    assert ("BL07", "error") not in found(section("Time box", "").replace("## Time box\n", ""))  # the front matter has it


def test_bl08_partial_delivery():
    assert ("BL08", "warn") in found(section("Time box", "About 45 minutes from this run's start."))


def test_bl09_override_blocks():
    assert ("BL09", "error") in found(GOOD + "\n## UPDATE: the goal is now three retries\n")
    assert ("BL09", "error") in found(GOOD + "\nThis supersedes the Goal above.\n")
    assert ("BL09", "error") not in found(GOOD + "\nUpdate the README when you are done.\n")


def test_bl10_self_score_contradiction():
    text = GOOD + "\nSelf-score honestly at the end.\nNo self-score in the report.\n"
    assert ("BL10", "error") in found(text)
    assert ("BL10", "error") not in found(GOOD + "\nNo self-score in the report.\n")


def test_bl11_and_bl33_executor_scope_and_push():
    text = replace("- Don't push: the commander merges after review.\n", "")
    assert ("BL11", "warn") in found(text)
    text = replace("- Do exactly and only what is asked.\n- Out of scope: the download client.", "- Keep the API.")
    assert ("BL33", "warn") in found(text)


def test_bl13_blocker_exit():
    text = replace("Ask first: public API changes, through `NEEDS_LEAD.md`.", "Ask first: public API changes.")
    assert ("BL13", "error") in found(text)
    assert ("BL13", "error") not in found(text.replace("seat: executor", "seat: commander"))


def test_bl14_room_for_judgment():
    assert ("BL14", "error") in found(section("Your call", "").replace("## Your call\n", ""))
    assert ("BL14", "error") in found(section("Your call", "Ask first: public API changes, `NEEDS_LEAD.md`."))
    issues = [i.message for i in lint(section("Your call", "You decide: the backoff. `NEEDS_LEAD.md`"), LISTING)]
    assert any("does not say what the executor asks first" in m for m in issues)


def test_bl15_no_plan_first_for_codex(tmp_path):
    text = GOOD + "\nShare your plan first and wait for approval before starting.\n"
    assert ("BL15", "error") in found(text)
    assert ("BL15", "error") not in found(text.replace("lane: codex", "lane: claude"))
    config = config_from_dict({"lanes": {"builder": {"adapter": "codex"}}}, tmp_path)  # the lane's adapter decides
    assert ("BL15", "error") in found(text.replace("lane: codex", "lane: builder"), config=config)


def test_bl18_bl19_bl34_bl35_gemini():
    gemini = GOOD.replace("lane: codex", "lane: gemini")
    assert ("BL18", "error") in found(gemini + "\nUse temperature 0.2 for this.\n")
    assert ("BL19", "error") in found(gemini + "\n<role>You are a dry critic.</role>\n")
    assert ("BL19", "error") not in found(gemini + "\n<role>You are a critic.</role>\n<precedence>Hard limits, then this task."
                                                   "</precedence>\n")
    assert ("BL34", "warn") in found(gemini + "\n<task>Write it.</task>\n")
    assert ("BL35", "warn") in found(gemini + "\nThink step by step.\n")
    assert ("BL35", "warn") not in found(GOOD + "\nThink step by step.\n")


def test_bl21_writer_copy_needs_facts():
    writer = GOOD.replace("seat: executor", "seat: writer\nkind: copy")
    assert ("BL21", "error") in found(writer)
    assert ("BL21", "error") not in found(writer.replace("## Context\n", "## Context\n- Facts of record: `docs/facts.md`\n"))


def test_bl22_secrets_are_flagged_without_being_repeated():
    secret = "sk-" + "a1B2c3D4" * 4
    issues = [i for i in lint(GOOD + f"\nUse the key {secret} for the upload.\n", LISTING) if i.id == "BL22"]
    assert issues and issues[0].severity == "error" and secret not in issues[0].message


def test_bl23_shouting():
    assert ("BL23", "warn") in found(GOOD + "\nCRITICAL: you MUST ALWAYS check. NEVER skip.\n")
    assert ("BL23", "warn") not in found(GOOD + "\nRead the JSON and YAML, then the TOML and README.\n")
    assert ("BL23", "warn") in found(GOOD + "\nDo it now!!\n")


def test_bl24_absolutes_need_a_reason():
    assert ("BL24", "warn") in found(GOOD + "\n- Never edit the config.\n")
    assert ("BL24", "warn") not in found(GOOD + "\n- Never edit the config, because the owner tunes it by hand.\n")
    with_limits = GOOD + "\n" + hard_limits_block((HardLimit("a", "Never write malware."),))
    assert ("BL24", "warn") not in found(with_limits)


def test_bl25_bl26_phrases():
    assert ("BL25", "warn") in found(GOOD + "\nAlways ask before editing.\n")
    assert ("BL26", "warn") in found(GOOD + "\nBe thorough and read every file.\n")


def test_bl27_unbounded_goal():
    unbounded = section("Goal", "Fix every bug in the app.")
    assert ("BL27", "warn") in found(unbounded)
    assert ("BL27", "error") in found(unbounded.replace("seat: executor", "seat: executor\nmode: persistent"))
    assert ("BL27", "warn") not in found(section("Goal", "Fix all 3 bugs listed in `docs/upload.md`."))


def test_bl28_why_needs_evidence():
    assert ("BL28", "warn") in found(section("Why", "It is broken and people are unhappy."))


def test_bl29_taste_bars():
    assert ("BL29", "warn") in found(section("Done when", "- `shots/upload.png` looks polished"))
    assert ("BL29", "warn") not in found(section("Done when", "- `shots/upload.png` looks polished; reference: `docs/upload.md`"))


def test_bl31_siblings_are_named():
    text = replace("task_type: bugfix", "task_type: bugfix\nsiblings: [b-12]")
    assert ("BL31", "warn") in found(text)
    assert ("BL31", "warn") not in found(text.replace("- Don't push", "- Sibling b-12 owns `docs/`.\n- Don't push"))


def test_bl32_report_shape():
    assert ("BL32", "warn") in found(section("Report", "Outcome first."))


def test_bl37_date_sensitive_goals():
    text = section("Goal", "Summarise the latest release notes in `docs/upload.md`.")
    assert ("BL37", "warn") in found(text)
    assert ("BL37", "warn") not in found(text + "\nToday's date: 2026-01-05\n")


def test_bl38_conflicting_pairs():
    assert ("BL38", "warn") in found(GOOD + "\nBe concise.\nThe answer should be exhaustive.\n")
    assert ("BL38", "warn") in found(GOOD + "\nDon't stop until the suite is green.\n")


def test_bl39_long_unchecked_step_lists():
    steps = "\n".join(f"{n}. do part {chr(96 + n)} of the work" for n in range(1, 7))
    assert ("BL39", "warn") in found(GOOD + "\n## Steps\n" + steps + "\n")
    checked = "\n".join(f"{n}. run `step{n}`" for n in range(1, 7))
    assert ("BL39", "warn") not in found(GOOD + "\n## Steps\n" + checked + "\n")


def test_bl40_rule_audits():
    audit = GOOD.replace("seat: executor", "seat: writer\nkind: audit")
    assert ("BL40", "warn") in found(audit)
    complete = audit + "\nQuote both rules. 'No conflict found' is fine. List files you did not open.\n"
    assert ("BL40", "warn") not in found(complete)


def test_tf01_referenced_paths_exist():
    text = replace("and `docs/upload.md`.", "and `docs/missing.md`.")
    issues = [i for i in lint(text, LISTING) if i.id == "TF01"]
    assert len(issues) == 1 and "docs/missing.md" in issues[0].message and issues[0].line > 0
    outputs = in_context("- Write the summary to `out/summary.md`, save `PREFLIGHT.md` and see `seats/PREFLIGHT.md`.")
    assert found(outputs) == set()
    assert found(text, listing=None) == set()  # no listing, no path check
    assert found(in_context("- Read `src/upload/` first.")) == set()  # a folder in the listing
    assert found(GOOD + "\nThe report goes to `out/missing/report.md`.\n") == set()  # Report lines name outputs
    assert ("TF01", "warn") in found(in_context("- Read C:/elsewhere/notes.md first."))


def test_tf01_resolves_absolute_paths_under_the_root(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "upload.md").write_text("x", encoding="utf-8")
    text = in_context(f"- Read {(tmp_path / 'docs' / 'upload.md').as_posix()} first.")
    assert found(text, root=tmp_path) == set()
    missing = in_context(f"- Read {(tmp_path / 'docs' / 'gone.md').as_posix()} first.")
    assert ("TF01", "error") in found(missing, root=tmp_path)


def test_tf02_context_rules_per_task_type():
    config = seats_from_tables({"context_rules": {"look": ["refs/approved/{subject}*"], "ui-design": ["research/*.md"]}}, {})
    look = GOOD.replace("task_type: bugfix", "task_type: look\nsubject: lamp")
    listing = (*LISTING, "refs/approved/lamp_v3.png", "research/menus.md")
    issues = [i for i in lint(look, listing, config) if i.id == "TF02"]
    assert len(issues) == 1 and "found: refs/approved/lamp_v3.png" in issues[0].message
    cited = look.replace("## Context\n", "## Context\n- Approved reference (spec): `refs/approved/lamp_v3.png`\n")
    assert ("TF02", "error") not in found(cited, listing, config)
    unnamed = GOOD.replace("task_type: bugfix", "task_type: look")
    assert any("does not give subject" in i.message for i in lint(unnamed, listing, config))
    design = GOOD.replace("task_type: bugfix", "task_type: ui-design")
    assert ("TF02", "error") in found(design, LISTING, config)
    assert "no file in the folder matches" in next(i.message for i in lint(design, LISTING, config) if i.id == "TF02")
    assert ("TF02", "error") not in found(design, listing, config, task_type="bugfix")


def test_tf03_opposite_rules():
    text = GOOD + ("\n- Always run the full test suite before you report, because CI is slow.\n"
                   "- Never run the full test suite before you report, because CI is slow.\n")
    assert ("TF03", "error") in found(text)


def test_tf04_owner_requests_travel_verbatim():
    owner = GOOD.replace("task_type: bugfix", "task_type: bugfix\norigin: owner")
    assert ("TF04", "error") in found(owner)
    assert ("TF04", "error") not in found(owner.replace("## Goal", "Owner's request, verbatim: make uploads retry\n\n## Goal"))


def test_tf05_reference_images_need_a_role():
    listing = (*LISTING, "refs/door.png")
    assert ("TF05", "warn") in found(in_context("- Use `refs/door.png` for the frame."), listing)
    assert ("TF05", "warn") not in found(in_context("- Use `refs/door.png` (inspiration) for the frame."), listing)
    assert found(in_context("- Save the frame to `refs/door.png`."), listing) == set()  # an output, not a reference


def test_tf06_unsourced_conditions():
    assert ("TF06", "warn") in found(GOOD + "\nIf the import fails, skip the preview step.\n")
    assert ("TF06", "warn") not in found(GOOD + "\nIf the import fails, skip the preview step (owner decision D12).\n")


def test_tf07_unfilled_placeholders():
    assert ("TF07", "error") in found(section("Goal", "{goal}"))
    assert ("TF07", "error") not in found(GOOD + "\nThe JSON looks like `{\"a\": 1}`.\n")


# -- settings, parsing, helpers ----------------------------------------------------------------------


def test_rules_can_be_disabled_or_change_severity():
    text = GOOD + "\nAlways ask before editing.\n"
    config = seats_from_tables({"lint": {"disabled": ["BL25"]}}, {})
    assert found(text, config=config) == set()
    config = seats_from_tables({"lint": {"severity": {"BL25": "error"}}}, {})
    assert ("BL25", "error") in found(text, config=config)


def test_parse_brief_reads_headings_tags_and_labels():
    brief = parse_brief("---\nseat: writer\n---\n# Report generator fix\n\n## Goal\nG\n<acceptance>a; b</acceptance>\n"
                        "Time box: 30 minutes from start.\n")
    assert brief.meta == {"seat": "writer"} and brief.body_start == 3
    assert brief.sections[0].key == ""  # an H1 title above the sections is not a section
    assert brief.text("goal").startswith("G") and brief.text("acceptance") == "a; b"
    assert brief.text("time_box") == "30 minutes from start."


def test_referenced_paths_finds_paths_and_skips_prose():
    text = "Read `docs/a.md`, src/b/c.py and C:\\work\\d.txt; ratio 3/10, and/or 2026/01/05, see https://x.y/z.\n" \
           "```\nignored/in/code.md\n```\n`uv run pytest` and `notes.md`"
    assert [path for _, path in referenced_paths(text)] == ["docs/a.md", "src/b/c.py", "C:/work/d.txt", "notes.md"]


def test_listing_reads_a_folder(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("x", encoding="utf-8")
    (tmp_path / ".trefoil").mkdir()
    (tmp_path / ".trefoil" / "state.sqlite").write_text("x", encoding="utf-8")
    assert brieflint.listing(tmp_path) == ("docs/a.md",)
    assert found(replace("and `docs/upload.md`.", "and `docs/a.md`."), listing=tmp_path) == {("TF01", "error")}


def test_issue_helpers():
    issues = [LintIssue("BL07", "error", "no time box"), LintIssue("BL08", "warn", "no partial", 4)]
    assert errors(issues) == issues[:1] and has_errors(issues)
    text = render_issues(issues)
    assert "1 error(s), 1 warning(s)" in text and "warn BL08 (line 4): no partial" in text
    assert render_issues([]) == "brief lint: no issues"
    assert issues[1].to_dict() == {"id": "BL08", "severity": "warn", "message": "no partial", "line": 4}


# -- the brief's file list against the write list (TF08, TF09) --------------------------------

WRITES = replace("- `docs/upload.md` mentions the retry",
                 "- `docs/upload.md` mentions the retry\n- Proof: `proof/upload/retry.log` holds the three attempts")


def test_a_done_criterion_outside_the_write_list_is_an_error_with_the_path():
    assert ("TF08", "error") not in found(WRITES)  # no write list known: nothing to compare
    assert ("TF08", "error") not in found(WRITES, allowed_writes=["src/upload/**", "docs/**", "proof/**"])
    issues = [issue for issue in lint(WRITES, LISTING, allowed_writes=["src/upload/**", "docs/**"]) if issue.id == "TF08"]
    (issue,) = issues
    assert "the brief writes proof/upload/retry.log, which no write-list entry covers (src/upload/**, docs/**)" in issue.message
    assert issue.line and "proof/upload/retry.log" in WRITES.split("\n")[issue.line - 1]
    # the task's own folder is always writable, and a bare file name is a file in it
    assert ("TF08", "error") not in found(WRITES, allowed_writes=["src/upload/**", "docs/**"], task_folder="proof/upload")


def test_a_relative_path_is_read_from_the_task_folder_unless_its_folder_is_a_project_folder():
    allowed = ["src/upload/**", "docs/**"]
    # nothing named proof/ in the project: the job makes it in its own folder, as the admission guard reads it
    assert ("TF08", "error") not in found(WRITES, allowed_writes=allowed, task_folder="work/t1")
    assert ("TF08", "error") not in found(WRITES, (*LISTING, "work/t1/proof/old.log", "proof/a.log"),
                                          allowed_writes=allowed, task_folder="work/t1")
    # proof/ is a folder of the project and the task folder has none: the write list left it out
    (issue,) = [issue for issue in lint(WRITES, (*LISTING, "proof/a.log"), allowed_writes=allowed, task_folder="work/t1")
                if issue.id == "TF08"]
    assert "proof/ is a folder of the project, so the path is read from the project root" in issue.message
    assert ("TF08", "error") not in found(WRITES, (*LISTING, "proof/a.log"), allowed_writes=[*allowed, "proof/**"],
                                          task_folder="work/t1")


def test_done_when_checks_in_the_front_matter_count_as_files_the_job_must_write():
    card = replace("time_box_minutes: 45\n", "time_box_minutes: 45\ndone_when:\n  - test_report: {path: build/junit.xml, min_passed: 3}\n"
                                             "  - file_matches: {path: docs/facts.md, sha256: abc}\n  - command: uv run pytest -q\n")
    messages = [issue.message for issue in lint(card, LISTING, allowed_writes=["docs/**"]) if issue.id == "TF08"]
    assert len(messages) == 1 and messages[0].startswith("a done_when check needs build/junit.xml, which no write-list entry covers")
    assert ("TF08", "error") not in found(card, allowed_writes=["docs/**", "build/**"])
    # the gate resolves a done_when path against the project root, so the task folder does not cover it
    assert ("TF08", "error") in found(card, allowed_writes=["docs/**"], task_folder="work/t1")
    assert ("TF08", "error") not in found(card.replace("build/junit.xml", "work/t1/junit.xml"), allowed_writes=["docs/**"],
                                          task_folder="work/t1")


def test_a_write_list_in_the_front_matter_wins_over_the_one_passed_in():
    card = replace("time_box_minutes: 45\n", "time_box_minutes: 45\nallowed_writes: [\"docs/**\", \"proof/**\"]\n", WRITES)
    assert ("TF08", "error") not in found(card, allowed_writes=["src/**"])
    narrow = replace("time_box_minutes: 45\n", "time_box_minutes: 45\nallowed_writes: [\"docs/**\"]\n", WRITES)
    assert ("TF08", "error") in found(narrow, allowed_writes=["docs/**", "proof/**"])


WIDE_LISTING = (*LISTING, *(f"src/pkg{n // 10}/module{n}.py" for n in range(60)), *(f"work/t1/note{n}.txt" for n in range(40)))


def test_a_write_list_much_wider_than_the_briefs_files_is_a_warning():
    allowed = ["docs/**", "proof/**"]
    assert ("TF09", "warn") not in found(WRITES, WIDE_LISTING, allowed_writes=allowed)  # the write list covers the 3 files under docs/, the brief names 2
    wide = ["docs/**", "proof/**", "src/**"]
    (issue,) = [issue for issue in lint(WRITES, WIDE_LISTING, allowed_writes=wide) if issue.id == "TF09"]
    assert issue.severity == "warn" and "covers 63 files in the folder, the brief names 2 (more than 20 times as many)" in issue.message
    # the job's own folder is not counted, however much is in it
    assert ("TF09", "warn") not in found(WRITES, WIDE_LISTING, allowed_writes=[*allowed, "work/t1/**"], task_folder="work/t1")
    # no folder listing or no single file named: nothing to compare
    assert ("TF09", "warn") not in found(WRITES, None, allowed_writes=wide)
    assert ("TF09", "warn") not in found(GOOD.replace("- `docs/upload.md` mentions the retry\n", ""), WIDE_LISTING, allowed_writes=wide)


def test_the_width_that_warns_is_configurable_and_zero_turns_it_off():
    wide = ["docs/**", "proof/**", "src/**"]
    for width, expected in ((40, False), (0, False), (5, True), (31.5, False), (31, True)):
        config = seats_from_tables({"lint": {"allowlist_width": width}})
        assert (("TF09", "warn") in found(WRITES, WIDE_LISTING, config, allowed_writes=wide)) is expected, width
    with pytest.raises(Exception) as caught:
        seats_from_tables({"lint": {"allowlist_width": -1}})
    assert "allowlist_width must be a number, 0 or more" in "\n".join(caught.value.problems)
