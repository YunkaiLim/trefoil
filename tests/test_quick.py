from pathlib import Path
from types import SimpleNamespace

import pytest

from trefoil.cards import load_card
from trefoil.config import config_from_dict
from trefoil.quick import (
    ALLOWED_WRITES_FILE,
    DONE_WHEN_FILE,
    EFFORT_FILE,
    EFFORT_REASON_FILE,
    TASK_FILE,
    QuickError,
    QuickSettings,
    build_task_folder,
    load_settings,
)

TEMPLATES = {
    "time_box_minutes": 90,
    "areas": {
        "docs": {
            "allowed_writes": ["docs/**", "{folder}/notes/**"],
            "rules": ["Keep each page under 200 lines because pages are read on small screens."],
            "task_type": "docs",
        },
        "assets": {
            "allowed_writes": ["assets/props/**"],
            "done_when": [{"file_exists": "{folder}/out/preview.png"}, {"diff_paths": ["assets/props/**", "{folder}/**"]}],
            "resource_class": "gpu-heavy",
            "time_box_minutes": 45,
            "skills": ["mesh-cleanup"],
            "resources": ["slot:engine", "vram_mb:4000"],
            "seat": "executor",
        },
    },
}

BRIEF = "Rewrite the install page so a new user can follow it. The current one skips the config step."


def effort_fn(brief, task_type, lane):
    return "medium", (f"task type {task_type} defaults to medium", f"lane {lane} has no cap")


@pytest.fixture
def config(tmp_path):
    return config_from_dict({"lanes": {"writer": {"adapter": "fake"}}}, root=tmp_path)


def make_skill(root: Path, name: str, description: str) -> None:
    path = root / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(f"---\nname: {name}\ndescription: {description}\n---\nSECRET BODY\n", encoding="utf-8")


def test_writes_every_file_and_a_valid_card(config, tmp_path):
    result = build_task_folder(BRIEF, "docs", "writer", "jobs/install-page", config, effort_fn, templates=TEMPLATES)
    folder = tmp_path / "jobs" / "install-page"
    assert result.folder == folder and not result.dry_run
    assert [path.name for path in result.written] == [TASK_FILE, EFFORT_FILE, EFFORT_REASON_FILE, ALLOWED_WRITES_FILE,
                                                      DONE_WHEN_FILE]
    card = load_card(folder / TASK_FILE)
    assert card.goal == "Rewrite the install page so a new user can follow it."
    assert (card.lane, card.task_type, card.resource_class, card.effort, card.time_box_minutes) == (
        "writer", "docs", "light", "medium", 90)
    assert [check.kind for check in card.done_when] == ["file_matches", "diff_paths"]
    assert card.done_when[0].spec["path"] == "jobs/install-page/DONE.txt"
    assert card.done_when[1].spec["allowed"] == ["jobs/install-page/**", "docs/**", "jobs/install-page/notes/**"]
    assert (folder / EFFORT_FILE).read_text(encoding="utf-8") == "medium\n"
    assert (folder / EFFORT_REASON_FILE).read_text(encoding="utf-8").splitlines() == [
        "task type docs defaults to medium", "lane writer has no cap"]
    assert (folder / ALLOWED_WRITES_FILE).read_text(encoding="utf-8").splitlines() == [
        "jobs/install-page/**", "docs/**", "jobs/install-page/notes/**"]
    done = (folder / DONE_WHEN_FILE).read_text(encoding="utf-8").splitlines()
    assert done[0].startswith("- file jobs/install-page/DONE.txt matches the pattern")
    body = card.body
    assert "## Brief\n\n" + BRIEF in body
    assert "## Area rules (docs)\n\n- Keep each page under 200 lines because" in body
    assert "- `docs/**`" in body
    assert "## Done when\n\n- file jobs/install-page/DONE.txt matches the pattern" in body
    assert "TIME BOX: 90 min from this run's start. At the box:" in body
    assert "partial:" in body


@pytest.mark.parametrize("text, done", [
    ("All steps finished.\n", True),
    ("partial: the screenshots are left\n", False),
    ("  PARTIAL: tests\n", False),
    ("", False),
    ("\n\n", False),
])
def test_default_done_check_refuses_partial_delivery(text, done):
    import re

    from trefoil.quick import NOT_PARTIAL

    assert (re.search(NOT_PARTIAL, text, re.MULTILINE) is not None) is done


def test_dry_run_returns_text_and_writes_nothing(config, tmp_path):
    result = build_task_folder(BRIEF, "docs", "writer", tmp_path / "jobs" / "dry", config, effort_fn,
                               templates=TEMPLATES, dry_run=True)
    assert result.dry_run and result.written == ()
    assert not (tmp_path / "jobs").exists()
    assert result.files[EFFORT_FILE] == "medium\n"
    assert result.files[TASK_FILE].startswith("---\ngoal: Rewrite the install page")
    assert result.card.effort == "medium"


def test_area_template_overrides_and_skills(config, tmp_path):
    roots = [tmp_path / "skills"]
    make_skill(roots[0], "mesh-cleanup", "Fix normals and duplicate vertices before export.")
    make_skill(roots[0], "naming", "Asset naming rules.")
    result = build_task_folder("Make three crates for the dock scene.", "assets", "writer", "jobs/crates", config,
                               effort_fn, skills=["naming"], templates=TEMPLATES, skill_roots=roots)
    card = result.card
    assert card.resource_class == "gpu-heavy" and card.time_box_minutes == 45 and card.seat == "executor"
    assert card.task_type == "assets"
    assert card.skills == ("mesh-cleanup", "naming")
    assert card.resources == ("slot:engine", "vram_mb:4000")
    assert card.done_when[0].spec["path"] == "jobs/crates/out/preview.png"
    assert card.done_when[1].spec["allowed"] == ["assets/props/**", "jobs/crates/**"]
    text = result.files[TASK_FILE]
    body_start = text.index("\n---\n") + 5
    assert text[body_start:].lstrip().startswith("Read these skill files first:\n- skills/mesh-cleanup/SKILL.md: Fix normals")
    assert "SECRET BODY" not in text


def test_effort_choice_objects_are_accepted(config, tmp_path):
    def choice(brief, task_type, lane):
        return SimpleNamespace(effort="low", reasons=("brief is short",))

    result = build_task_folder(BRIEF, "docs", "writer", "jobs/a", config, choice, templates=TEMPLATES, dry_run=True)
    assert result.files[EFFORT_REASON_FILE] == "brief is short\n"


def test_missing_effort_is_a_clear_error_and_nothing_is_written(config, tmp_path):
    with pytest.raises(QuickError) as info:
        build_task_folder(BRIEF, "docs", "writer", "jobs/a", config, None, templates=TEMPLATES)
    assert info.value.problems[0].startswith("needs effort:")
    assert not (tmp_path / "jobs").exists()


@pytest.mark.parametrize("result, fragment", [
    (("turbo", ("why",)), "not one of"),
    (("high", ()), "gave no reason"),
    ("high", "must return (effort, reasons)"),
])
def test_bad_effort_results_are_refused(config, result, fragment):
    with pytest.raises(QuickError, match="needs effort") as info:
        build_task_folder(BRIEF, "docs", "writer", "jobs/a", config, lambda *a: result, templates=TEMPLATES)
    assert any(fragment in problem for problem in info.value.problems)


def test_every_problem_is_listed(config):
    with pytest.raises(QuickError) as info:
        build_task_folder("  ", "nowhere", "ghost", "jobs/a", config, effort_fn, templates=TEMPLATES)
    problems = info.value.problems
    assert "the brief is empty" in problems
    assert any("unknown area 'nowhere' (known: assets, docs)" in problem for problem in problems)
    assert any("unknown lane 'ghost'" in problem for problem in problems)


def test_unknown_skill_is_refused(config, tmp_path):
    with pytest.raises(QuickError, match="unknown skill 'missing'"):
        build_task_folder(BRIEF, "docs", "writer", "jobs/a", config, effort_fn, skills=["missing"],
                          templates=TEMPLATES, skill_roots=[tmp_path / "none"])


def test_stale_done_marker_is_refused_even_with_overwrite(config, tmp_path):
    folder = tmp_path / "jobs" / "old"
    folder.mkdir(parents=True)
    (folder / "DONE.txt").write_text("done\n", encoding="utf-8")
    with pytest.raises(QuickError, match="DONE.txt already exists: archive it first"):
        build_task_folder(BRIEF, "docs", "writer", folder, config, effort_fn, templates=TEMPLATES, overwrite=True)


def test_existing_files_need_overwrite(config, tmp_path):
    build_task_folder(BRIEF, "docs", "writer", "jobs/a", config, effort_fn, templates=TEMPLATES)
    with pytest.raises(QuickError) as info:
        build_task_folder(BRIEF, "docs", "writer", "jobs/a", config, effort_fn, templates=TEMPLATES)
    assert len(info.value.problems) == 5
    again = build_task_folder("Second round. Fix the config step.", "docs", "writer", "jobs/a", config, effort_fn,
                              templates=TEMPLATES, overwrite=True)
    assert again.card.goal == "Second round."


def test_project_root_is_not_a_task_folder(config, tmp_path):
    with pytest.raises(QuickError, match="not the project root"):
        build_task_folder(BRIEF, "docs", "writer", tmp_path, config, effort_fn, templates=TEMPLATES, dry_run=True)


def test_folder_outside_root_uses_absolute_paths(config, tmp_path):
    outside = tmp_path.parent / (tmp_path.name + "-outside") / "job"
    result = build_task_folder(BRIEF, "docs", "writer", outside, config, effort_fn, templates=TEMPLATES, dry_run=True)
    assert result.files[ALLOWED_WRITES_FILE].splitlines()[0] == outside.resolve().as_posix() + "/**"


def test_long_first_sentence_is_shortened_for_the_goal(config):
    brief = "word " * 100
    result = build_task_folder(brief, "docs", "writer", "jobs/a", config, effort_fn, templates=TEMPLATES, dry_run=True)
    assert len(result.card.goal) <= 200 and result.card.goal.endswith("...")


def test_templates_are_read_from_config_file(tmp_path):
    (tmp_path / "trefoil.toml").write_text(
        '[quick.areas.docs]\nallowed_writes = ["docs/**"]\n', encoding="utf-8")
    config = config_from_dict({}, root=tmp_path)
    result = build_task_folder(BRIEF, "docs", "claude", "jobs/a", config, effort_fn, dry_run=True)
    assert result.card.time_box_minutes == 120 and result.card.task_type == "docs"


def test_settings_validation_lists_every_problem():
    with pytest.raises(QuickError) as info:
        load_settings({
            "time_box_minutes": "2h",
            "resource_class": "huge",
            "colour": 1,
            "areas": {
                "bad area": {"allowed_writes": ["x"]},
                "empty": {},
                "wrong": {"allowed_writes": "docs/**", "rules": [1], "done_when": ["file_exists"], "seat": "pilot",
                          "time_box_minutes": 0, "resource_class": "huge", "colour": 2},
            },
        })
    problems = info.value.problems
    assert len(problems) == 12, problems
    assert any("time_box_minutes must be a positive whole number" in problem for problem in problems)
    assert any("[quick.areas.empty] allowed_writes is required" in problem for problem in problems)


def test_bare_areas_mapping_and_settings_object(config):
    settings = load_settings({"docs": {"allowed_writes": ["docs/**"]}})
    assert isinstance(settings, QuickSettings) and list(settings.areas) == ["docs"]
    result = build_task_folder(BRIEF, "docs", "writer", "jobs/a", config, effort_fn, templates=settings, dry_run=True)
    assert result.card.time_box_minutes == 120


def test_area_why_and_your_call_reach_the_brief_and_are_validated(config):
    templates = {"areas": {"docs": {"allowed_writes": ["docs/**"], "why": "Readers get stuck at step 3.",
                                    "your_call": "the wording"}}}
    result = build_task_folder(BRIEF, "docs", "writer", "jobs/a", config, effort_fn, templates=templates, dry_run=True)
    body = result.card.body
    assert "## Why\n\nReaders get stuck at step 3." in body and "You decide: the wording." in body
    assert "NEEDS_LEAD.md starting with `blocked: <why>`" in body and "## Hard limits" in body
    assert not [issue for issue in result.lint if issue.startswith("error")]
    with pytest.raises(QuickError, match=r"\[quick.areas.docs\] why must be text"):
        build_task_folder(BRIEF, "docs", "writer", "jobs/b", config, effort_fn,
                          templates={"areas": {"docs": {"allowed_writes": ["docs/**"], "why": 3}}})
