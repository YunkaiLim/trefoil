"""The hygiene check on synthetic instruction files."""

import json

import pytest

from trefoil import hygiene
from trefoil.hygiene import HygieneError, HygieneSettings, extract_rules, normalize


def write(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def findings(report, kind):
    return [(item.file, item.line, item.message) for item in report.findings if item.kind == kind]


CLEAN = """# Rules

- Run the tests before every commit, because a broken main blocks everyone.
- Keep commits small so that a revert stays cheap.
"""


# -- rule extraction --------------------------------------------------------------------


def test_rules_are_list_items_and_paragraphs_with_their_line_ranges():
    text = (
        "---\nname: demo\ndescription: Always ignored front matter\n---\n"
        "# Title\n\n"
        "A paragraph rule\nthat wraps.\n\n"
        "- First item\n  continues here\n- Second item\n\n"
        "```\n- not a rule, code\n```\n"
        "| a | table |\n"
        "@AGENTS.md\n"
        "1. Numbered item\n"
    )
    rules = extract_rules("X.md", text)
    assert [(rule.line, rule.end_line, rule.text, rule.ordered) for rule in rules] == [
        (7, 8, "A paragraph rule that wraps.", False),
        (10, 11, "First item continues here", False),
        (12, 12, "Second item", False),
        (19, 19, "Numbered item", True),
    ]


def test_normalize_ignores_case_marks_and_punctuation():
    assert normalize("**Never** push to `main`!") == normalize("never push to main.") == "never push to main"


# -- findings ---------------------------------------------------------------------------


def test_clean_files_have_no_findings(root):
    write(root, "AGENTS.md", CLEAN)
    report = hygiene.check(root)
    assert report.files == ("AGENTS.md",) and report.findings == () and report.diff == ""
    assert hygiene.render(report) == "Checked 1 file(s): AGENTS.md\nNo findings."


def test_duplicate_in_the_same_file_is_found_and_a_fix_is_proposed(root):
    write(root, "AGENTS.md", CLEAN + "\n## More\n\n- Keep commits **small** so that a revert stays cheap!\n- Something else entirely, since variety helps.\n")
    report = hygiene.check(root)
    assert findings(report, "duplicate") == [("AGENTS.md", 8, "says the same as AGENTS.md:4")]
    assert report.findings[0].fixable
    assert "-- Keep commits **small** so that a revert stays cheap!" in report.diff
    assert report.diff.startswith("--- a/AGENTS.md\n+++ b/AGENTS.md\n")
    assert "Something else entirely" in report.fixes["AGENTS.md"]
    assert report.fixes["AGENTS.md"].count("revert stays cheap") == 1


def test_duplicate_across_files_is_reported_without_a_fix(root):
    write(root, "AGENTS.md", CLEAN)
    write(root, "GEMINI.md", "- Keep commits small so that a revert stays cheap.\n")
    report = hygiene.check(root)
    assert findings(report, "duplicate") == [
        ("GEMINI.md", 1, "says the same as AGENTS.md:4; no fix proposed, because each file may be read without the other")
    ]
    assert report.fixes == {} and report.diff == ""


def test_duplicate_numbered_items_are_not_auto_fixed(root):
    write(root, "AGENTS.md", "1. Check the lock file since it pins versions.\n2. Other thing here, because reasons.\n3. Check the lock file since it pins versions.\n")
    report = hygiene.check(root)
    assert "renumbers the ones after it" in findings(report, "duplicate")[0][2]
    assert report.fixes == {}


def test_contradiction_is_found_within_and_across_files(root):
    write(root, "AGENTS.md", "- Always use tabs for indentation.\n- Prefer short functions. They are easier to test.\n- Do not prefer short functions.\n")
    write(root, "CLAUDE.md", "- Never use tabs for indentation.\n")
    report = hygiene.check(root)
    assert findings(report, "contradiction") == [
        ("AGENTS.md", 3, "says the opposite of AGENTS.md:2 about: prefer short functions"),
        ("CLAUDE.md", 1, "says the opposite of AGENTS.md:1 about: use tabs for indentation"),
    ]


def test_rules_that_agree_are_not_contradictions(root):
    write(root, "AGENTS.md", "- Never push to main, because reviews happen on branches.\n- Do not push to main, since CI runs there.\n")
    assert findings(hygiene.check(root), "contradiction") == []


def test_dead_references_to_files_scripts_and_make_targets(root):
    write(root, "scripts/build.py", "print('hi')\n")
    write(root, "docs/GUIDE.md", "guide\n")
    write(root, "package.json", json.dumps({"scripts": {"lint": "eslint ."}}))
    write(root, "Makefile", "test:\n\tpytest\n\nVAR := 1\n")
    write(
        root,
        "AGENTS.md",
        "Read `docs/GUIDE.md` and `docs/OLD.md` first, because they explain the layout.\n\n"
        "- Build with `python scripts/build.py` or `python scripts/gone.py`, so that output is fresh.\n"
        "- Lint with `npm run lint` and `npm run typecheck`, since both gate merges.\n"
        "- Run `make test` and `make deploy`, because they wrap the right flags.\n"
        "- Also `./scripts/build.py --fast`, `GUIDE.md`, `MISSING.md` and `uv run pytest`, which all matter.\n"
        "- Placeholders like `cards/<name>.md`, `src/*.py`, `$HOME/x.md`, `--flag` and `https://example.invalid/a.md` are skipped, since nobody can check them.\n"
        "\n```\ncat docs/NOT_CHECKED.md `also/not.md`\n```\n",
    )
    assert findings(hygiene.check(root), "dead-reference") == [
        ("AGENTS.md", 1, "`docs/OLD.md` does not exist"),
        ("AGENTS.md", 3, "`python scripts/gone.py`: `scripts/gone.py` does not exist"),
        ("AGENTS.md", 4, "`npm run typecheck`: package.json has no script named `typecheck`"),
        ("AGENTS.md", 5, "`make deploy`: no make target named `deploy`"),
        ("AGENTS.md", 6, "`MISSING.md` does not exist"),
    ]


def test_programs_on_path_are_never_judged(root):
    write(root, "AGENTS.md", "- Run `uv run pytest`, `cargo build` and `definitely-not-installed --version`, because CI does the same.\n")
    assert hygiene.check(root).findings == ()


def test_dead_import_line_is_found(root):
    write(root, "CLAUDE.md", "@AGENTS.md\n")
    assert findings(hygiene.check(root), "dead-reference") == [("CLAUDE.md", 1, "imports `AGENTS.md`, which does not exist")]
    write(root, "AGENTS.md", CLEAN)
    assert hygiene.check(root).findings == ()


def test_references_resolve_relative_to_the_file_that_makes_them(root):
    write(root, ".claude/skills/deploy/SKILL.md", "---\nname: deploy\n---\nUse `helper.sh` and `./steps/one.md`, since they hold the details.\n")
    write(root, ".claude/skills/deploy/helper.sh", "echo hi\n")
    write(root, ".claude/skills/deploy/steps/one.md", "step\n")
    report = hygiene.check(root)
    assert report.files == (".claude/skills/deploy/SKILL.md", ".claude/skills/deploy/steps/one.md")
    assert findings(report, "dead-reference") == []


def test_oversized_files_are_flagged_by_lines_and_bytes(root):
    write(root, "AGENTS.md", "\n".join(f"- Note number {index} exists because of reason {index}." for index in range(12)) + "\n")
    report = hygiene.check(root, HygieneSettings(max_lines=10, max_bytes=100))
    message = findings(report, "oversized")[0][2]
    assert message.startswith("file is 12 lines (limit 10) and ") and "bytes (limit 100)" in message


def test_rules_without_a_reason_are_flagged_and_rules_with_one_are_not(root):
    write(
        root,
        "AGENTS.md",
        "- Never commit generated files.\n"
        "- Never commit secrets, because the history is public.\n"
        "- You must run the linter.\n"
        "- Always rebase so that history stays linear.\n"
        "- The build takes about a minute.\n",
    )
    assert findings(hygiene.check(root), "no-reason") == [
        ("AGENTS.md", 1, "rule gives no reason: Never commit generated files."),
        ("AGENTS.md", 3, "rule gives no reason: You must run the linter."),
    ]


def test_skills_and_workflows_are_checked_and_other_files_are_not(root):
    write(root, "AGENTS.md", CLEAN)
    write(root, ".claude/skills/release/SKILL.md", "- Never skip the changelog.\n")
    write(root, ".agent/workflows/ship.md", "- Always tag the release.\n")
    write(root, "docs/notes.md", "- Never read this file as rules.\n")
    write(root, "node_modules/pkg/AGENTS.md", "- Never mind.\n")
    report = hygiene.check(root)
    assert report.files == (".agent/workflows/ship.md", ".claude/skills/release/SKILL.md", "AGENTS.md")
    assert {item.file for item in report.findings} == {".agent/workflows/ship.md", ".claude/skills/release/SKILL.md"}


def test_files_setting_replaces_the_defaults(root):
    write(root, "AGENTS.md", "- Never do the thing.\n")
    write(root, "prompts/review.md", "- Never do the other thing.\n")
    report = hygiene.check(root, HygieneSettings.from_table({"files": ["prompts/**/*.md"]}))
    assert report.files == ("prompts/review.md",)


def test_settings_are_validated():
    with pytest.raises(HygieneError, match="max_lines must be a whole number"):
        HygieneSettings.from_table({"max_lines": 0})
    with pytest.raises(HygieneError, match="unknown key 'strict'"):
        HygieneSettings.from_table({"strict": True})


# -- never rewrite silently ----------------------------------------------------------------


def test_check_writes_nothing_and_apply_writes_exactly_the_diff(root):
    original = CLEAN + "- Keep commits small so that a revert stays cheap.\n"
    path = write(root, "AGENTS.md", original)
    report = hygiene.check(root)
    assert path.read_text(encoding="utf-8") == original  # the check itself changes nothing
    assert hygiene.apply(root, report) == ["AGENTS.md"]
    assert path.read_text(encoding="utf-8") == CLEAN
    assert hygiene.check(root).findings == ()


def test_apply_keeps_windows_line_endings(root):
    path = root / "AGENTS.md"
    path.write_bytes(b"- Keep commits small so that reverts are cheap.\r\n- Keep commits small so that reverts are cheap.\r\n- Other rule here, since it matters.\r\n")
    hygiene.apply(root, hygiene.check(root))
    assert path.read_bytes() == b"- Keep commits small so that reverts are cheap.\r\n- Other rule here, since it matters.\r\n"


def test_report_as_json(root):
    write(root, "AGENTS.md", "- Never commit generated files.\n")
    data = json.loads(hygiene.check(root).to_json())
    assert data["files"] == ["AGENTS.md"]
    assert data["findings"][0] == {
        "kind": "no-reason", "file": "AGENTS.md", "line": 1,
        "message": "rule gives no reason: Never commit generated files.", "related": "", "fixable": False,
    }  # fmt: skip


def test_no_instruction_files(root):
    assert hygiene.render(hygiene.check(root)) == "No instruction files were found to check."


def test_section_reasons_bare_labels_and_runtime_paths(root):
    write(root, "rules/a.md", """# Backups
**Rules from now on:**

- Never delete those backups.

**Why:** recovering them takes a week.

# Another section
- Always reply in Chinese.
- See `wip/orig` and `source_art/other.py` in the other repo.
- Logs go to `GOAL_STATUS.txt` at run time.
- See `unrelated/docs/x.md` or `../other/guide.md`.
# Another explanation
- Never run concurrent builds.

Because the output is shared.
""")
    write(root, "rules/b.md", "**Rules from now on:**")
    report = hygiene.check(root, HygieneSettings(files=("rules/*.md",)))
    assert [(f.kind, f.line) for f in report.findings] == [("no-reason", 9)]


def test_negation_chinese_and_missing_guard(root):
    write(root, "AGENTS.md", """- 永远保留备份。
- 永远不要保留备份。
- Always deploy the preview.
- Will not deploy the preview.
- Guard `./scripts/missing.py` keeps a copy.
""")
    report = hygiene.check(root, HygieneSettings.from_table({"check_guards": True}))
    assert len(findings(report, "contradiction")) == 2
    assert len(findings(report, "unenforced-rule")) == 1
