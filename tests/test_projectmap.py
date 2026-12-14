"""The project map: build from a scan, keep human text, track staleness, slice for prompts."""

import subprocess
from datetime import date

import pytest

from trefoil import projectmap
from trefoil.projectmap import MapError, MapSettings, parse_map

from conftest import init_git, requires_git

TODAY = date(2026, 1, 5)
SETTINGS = MapSettings()


def project(root):
    """A small synthetic project."""
    files = {
        "AGENTS.md": "# Rules\n",
        "pyproject.toml": "[project]\nname = 'demo'\n",
        "src/demo/__init__.py": '"""Demo package."""\n',
        "src/demo/engine.py": '"""Runs the simulation loop."""\n\nimport os\n',
        "src/demo/broken.py": "def oops(:\n",
        "tests/test_engine.py": "def test_it():\n    assert True\n",
        "docs/DECISIONS.md": "# Decisions\n\n## D1. Use SQLite\n\ntext\n\n## D2. One worker\n",
        "docs/STATUS.md": "# Status\n\n## Done\n\n## Not done\n",
    }
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def commit_all(root, message="change"):
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=root, check=True, capture_output=True)


def build_and_save(root, today=TODAY):
    project_map, added = projectmap.build(root, SETTINGS, today)
    projectmap.save_map(root, SETTINGS, project_map)
    return project_map, added


# -- build ---------------------------------------------------------------------------


def test_build_creates_the_four_layers_from_a_scan(root):
    project_map, added = build_and_save(project(root))
    assert added == ["architecture", "module-docs", "module-src-demo", "module-tests", "decisions", "state"]
    assert [section.layer for section in project_map.sections] == [
        "architecture", "modules", "modules", "modules", "decisions", "state",
    ]  # fmt: skip
    text = (root / "docs" / "PROJECT_MAP.md").read_text(encoding="utf-8")
    assert "- `engine.py`: Runs the simulation loop." in text
    assert "- `broken.py`\n" in text  # a file that does not parse is listed without a summary, never run
    assert "- D1. Use SQLite\n- D2. One worker" in text
    assert "See `docs/STATUS.md`." in text


def test_map_builds_on_agents_md_instead_of_copying_it(root):
    build_and_save(project(root))
    text = (root / "docs" / "PROJECT_MAP.md").read_text(encoding="utf-8")
    assert "The rules for agents are in [AGENTS.md](../AGENTS.md)." in text
    assert "# Rules" not in text


def test_every_section_carries_a_verified_date_and_commit(root):
    project_map, _ = build_and_save(project(root))
    assert all(section.verified == "2026-01-05" for section in project_map.sections)
    marker = project_map.get("module-src-demo").marker()
    assert marker == "<!-- trefoil:section id=module-src-demo layer=modules paths=src/demo/** verified=2026-01-05 commit=none -->"


def test_build_keeps_existing_text_and_only_adds_what_is_missing(root):
    build_and_save(project(root))
    path = root / "docs" / "PROJECT_MAP.md"
    edited = path.read_text(encoding="utf-8").replace(
        "Describe here how the parts fit together: what calls what, and where data lives.",
        "The engine reads cards and writes results to SQLite.",
    )
    path.write_text(edited, encoding="utf-8")
    (root / "tools").mkdir()
    (root / "tools" / "build.py").write_text('"""Builds the release."""\n', encoding="utf-8")

    project_map, added = build_and_save(root, today=date(2026, 2, 1))
    assert added == ["module-tools"]
    assert "The engine reads cards and writes results to SQLite." in project_map.get("architecture").body
    assert project_map.get("architecture").verified == "2026-01-05"  # untouched sections keep their stamp
    assert project_map.get("module-tools").verified == "2026-02-01"
    assert [s.id for s in project_map.sections if s.layer == "modules"] == [
        "module-docs", "module-src-demo", "module-tests", "module-tools",
    ]  # fmt: skip


def test_build_twice_changes_nothing(root):
    build_and_save(project(root))
    before = (root / "docs" / "PROJECT_MAP.md").read_text(encoding="utf-8")
    _, added = build_and_save(root, today=date(2026, 3, 1))
    assert added == [] and (root / "docs" / "PROJECT_MAP.md").read_text(encoding="utf-8") == before


def test_ignored_folders_and_the_map_itself_are_not_listed(root):
    project(root)
    (root / "node_modules" / "left-pad").mkdir(parents=True)
    (root / "node_modules" / "left-pad" / "index.js").write_text("x", encoding="utf-8")
    build_and_save(root)
    project_map, _ = build_and_save(root)
    text = project_map.render()
    assert "node_modules" not in text and "PROJECT_MAP.md" not in text


def test_parse_and_render_round_trip(root):
    project_map, _ = build_and_save(project(root))
    assert parse_map(project_map.render()) == parse_map(parse_map(project_map.render()).render())
    assert parse_map(project_map.render()).sections == project_map.sections


@pytest.mark.parametrize(
    "text, problem",
    [
        ("<!-- trefoil:section layer=modules -->\n## X\n", "invalid id"),
        ("<!-- trefoil:section id=a layer=attic -->\n## X\n", "layer must be one of"),
        ("<!-- trefoil:section id=a layer=state -->\nx\n<!-- trefoil:section id=a layer=state -->\ny\n", "more than once"),
    ],
)
def test_broken_markers_are_rejected(text, problem):
    with pytest.raises(MapError, match=problem):
        parse_map(text)


def test_settings_reject_unknown_keys():
    with pytest.raises(MapError, match="unknown key 'colour'"):
        MapSettings.from_table({"colour": "blue"})
    assert MapSettings.from_table({"path": "MAP.md"}).path == "MAP.md"


# -- status and verify -------------------------------------------------------------------


@requires_git
def test_a_section_goes_stale_when_its_files_change_and_fresh_again_after_verify(root):
    init_git(project(root))
    build_and_save(root)
    commit_all(root, "map")

    def states():
        loaded = projectmap.load_map(root, SETTINGS)
        return {item.section.id: item.state for item in projectmap.status(root, loaded, SETTINGS.path)}

    assert set(states().values()) == {"fresh"}

    (root / "src" / "demo" / "engine.py").write_text('"""Runs two loops now."""\n', encoding="utf-8")
    commit_all(root, "engine")
    assert states() == {
        "architecture": "fresh", "module-docs": "fresh", "module-src-demo": "stale",
        "module-tests": "fresh", "decisions": "fresh", "state": "fresh",
    }  # fmt: skip
    stale = [i for i in projectmap.status(root, projectmap.load_map(root, SETTINGS), SETTINGS.path) if i.state == "stale"][0]
    assert stale.changed == ("src/demo/engine.py",) and "1 described path(s) changed since" in stale.detail

    updated, ids = projectmap.verify(root, projectmap.load_map(root, SETTINGS), ["module-src-demo"], date(2026, 6, 1))
    projectmap.save_map(root, SETTINGS, updated)
    assert ids == ["module-src-demo"]
    assert updated.get("module-src-demo").verified == "2026-06-01"
    assert updated.get("module-docs").verified == "2026-01-05"
    assert set(states().values()) == {"fresh"}  # editing the map itself never makes a section stale


@requires_git
def test_uncommitted_edits_also_count_as_changes(root):
    init_git(project(root))
    build_and_save(root)
    commit_all(root, "map")
    (root / "docs" / "DECISIONS.md").write_text("# Decisions\n\n## D1. Use Postgres\n", encoding="utf-8")
    states = {i.section.id: i.state for i in projectmap.status(root, projectmap.load_map(root, SETTINGS), SETTINGS.path)}
    assert states["decisions"] == "stale" and states["module-docs"] == "stale" and states["state"] == "fresh"


def test_without_git_staleness_is_unknown_not_guessed(root):
    project_map, _ = build_and_save(project(root))
    assert {item.state for item in projectmap.status(root, project_map, SETTINGS.path)} == {"unknown"}


def test_verify_rejects_unknown_names(root):
    project_map, _ = build_and_save(project(root))
    with pytest.raises(MapError, match="no such section or layer: nope"):
        projectmap.verify(root, project_map, ["nope"], TODAY)


# -- slices ---------------------------------------------------------------------------------


def test_select_by_id_or_layer_keeps_map_order_and_reports_misses(root):
    project_map, _ = build_and_save(project(root))
    chosen, missing = project_map.select(["state", "modules", "state", "ghost"])
    assert [section.id for section in chosen] == ["state", "module-docs", "module-src-demo", "module-tests"]
    assert missing == ["ghost"]


def test_slice_text_carries_the_last_verified_line(root):
    project_map, _ = build_and_save(project(root))
    text = projectmap.slice_text(project_map.select(["decisions"])[0])
    assert text.startswith("## Key decisions")
    assert text.endswith("_(decisions: last verified 2026-01-05 at commit unknown)_")


def test_design_localized_checklists_and_placeholders(root):
    empty, _ = build_and_save(root)
    assert not empty.get("decisions").verified and not empty.get("state").verified
    (root / SETTINGS.path).unlink()
    for name in ("DESIGN01.md", "intro_zh.md", "CHECKLIST.txt"):
        (root / name).write_text("# Context\n## Evidence")
    current, _ = build_and_save(root)
    assert set(current.get("decisions").paths) == {"DESIGN01.md", "intro_zh.md"}
    assert set(current.get("state").paths) == {"CHECKLIST.txt", "intro_zh.md"}
