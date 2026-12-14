from pathlib import Path

import pytest

from trefoil.skills import (
    DEFAULT_ROOTS,
    SECTION_TITLE,
    SkillRef,
    SkillsError,
    discover,
    prompt_section,
    read_front_matter,
    resolve,
    roots_from_config,
    suggest,
)

BODY_MARKER = "BODY-TEXT-THAT-MUST-NOT-LEAK"


def make_skill(root: Path, folder: str, description: str | None, name: str | None = None, body: str = BODY_MARKER) -> Path:
    path = root / folder / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = []
    if name is not None:
        meta.append(f"name: {name}")
    if description is not None:
        meta.append(f"description: {description}")
    path.write_text("---\n" + "\n".join(meta) + "\n---\n\n# Title\n\n" + body + "\n", encoding="utf-8")
    return path


@pytest.fixture
def roots(tmp_path):
    first, second = tmp_path / "project" / ".claude" / "skills", tmp_path / "shared" / "skills"
    make_skill(first, "mesh-cleanup", "Fix normals, remove duplicate vertices and check manifold meshes before export.",
               name="mesh-cleanup")
    make_skill(first, "release-notes", "Write short release notes from merged pull requests.")
    make_skill(second, "mesh-cleanup", "An older copy that should be shadowed.")
    make_skill(second, "video-capture", "Record engine footage and encode clips for trailers.")
    (second / "not-a-skill").mkdir()
    return [first, second]


def test_resolve_reads_front_matter_first_root_wins(roots):
    resolved = resolve(["mesh-cleanup", "video-capture"], roots)
    assert [ref.name for ref in resolved] == ["mesh-cleanup", "video-capture"]
    name, path, description = resolved[0]
    assert path == roots[0] / "mesh-cleanup" / "SKILL.md"
    assert description.startswith("Fix normals")
    assert isinstance(resolved[1], SkillRef) and resolved[1].path.parent.parent == roots[1]


def test_resolve_lists_every_unknown_or_bad_name(roots):
    with pytest.raises(SkillsError) as info:
        resolve(["nope", "../escape", "mesh-cleanup", "missing-too"], roots)
    problems = info.value.problems
    assert len(problems) == 3
    assert any("unknown skill 'nope'" in problem for problem in problems)
    assert any("'../escape'" in problem for problem in problems)


def test_front_matter_only_and_folder_name_fallback(tmp_path):
    path = make_skill(tmp_path, "plain", "One line.\n  continued", body=BODY_MARKER)
    meta = read_front_matter(path)
    assert meta == {"description": "One line. continued"}
    ref = resolve(["plain"], [tmp_path])[0]
    assert ref.name == "plain" and BODY_MARKER not in ref.description


def test_loose_front_matter_with_unquoted_colons(tmp_path):
    path = tmp_path / "loose" / "SKILL.md"
    path.parent.mkdir()
    path.write_text("---\nname: loose\ndescription: Use when: building things: fast\n---\nbody\n", encoding="utf-8")
    assert resolve(["loose"], [tmp_path])[0].description == "Use when: building things: fast"


def test_missing_or_unclosed_front_matter_gives_empty_description(tmp_path):
    (tmp_path / "none").mkdir()
    (tmp_path / "none" / "SKILL.md").write_text("# no front matter\n", encoding="utf-8")
    (tmp_path / "open").mkdir()
    (tmp_path / "open" / "SKILL.md").write_text("---\ndescription: never closed\n", encoding="utf-8")
    refs = {ref.name: ref.description for ref in resolve(["none", "open"], [tmp_path])}
    assert refs == {"none": "", "open": ""}


def test_long_description_is_cut_to_one_line(tmp_path):
    make_skill(tmp_path, "long", "word " * 200)
    description = resolve(["long"], [tmp_path])[0].description
    assert len(description) <= 300 and description.endswith("...") and "\n" not in description


def test_discover_skips_missing_roots_and_folders_without_skill_file(roots, tmp_path):
    found = discover([tmp_path / "missing", *roots])
    assert [ref.name for ref in found] == ["mesh-cleanup", "release-notes", "video-capture"]
    assert found[0].description.startswith("Fix normals")


def test_suggest_ranks_by_overlap_name_counts_double(roots):
    matches = suggest("Clean up the mesh: normals look inverted and there are duplicate vertices", roots)
    assert matches[0].name == "mesh-cleanup"
    assert matches[0].matched == ("duplicate", "mesh", "normal", "vertice")
    assert matches[0].score == 5.0  # "mesh" is in the name, so it counts twice
    assert all(match.score > 0 for match in matches)
    assert "release-notes" not in [match.name for match in matches]
    trailer = suggest("Capture a trailer clip from the engine", roots, top=1)
    assert [match.name for match in trailer] == ["video-capture"]


def test_plural_forms_meet():
    from trefoil.skills import _words

    assert _words("meshes boxes categories textures") == ["mesh", "box", "category", "texture"]


def test_suggest_edge_cases(roots):
    assert suggest("", roots) == []
    assert suggest("the and for", roots) == []
    with pytest.raises(ValueError):
        suggest("mesh", roots, top=0)


def test_prompt_section_lists_paths_and_descriptions_never_bodies(roots, tmp_path):
    resolved = resolve(["mesh-cleanup", "release-notes"], roots)
    text = prompt_section(resolved, base=tmp_path / "project")
    lines = text.splitlines()
    assert lines[0] == SECTION_TITLE
    assert lines[1].startswith("- .claude/skills/mesh-cleanup/SKILL.md: Fix normals")
    assert len(lines) == 3
    assert BODY_MARKER not in text
    assert prompt_section([]) == ""
    outside = prompt_section(resolve(["video-capture"], roots), base=tmp_path / "project")
    assert outside.splitlines()[1].startswith("- " + (roots[1] / "video-capture" / "SKILL.md").as_posix())


def test_prompt_section_accepts_suggestions(roots):
    text = prompt_section(suggest("mesh normals", roots))
    assert "mesh-cleanup/SKILL.md" in text


def test_roots_from_config(tmp_path):
    defaults = roots_from_config(tmp_path, {})
    assert defaults[:3] == tuple(tmp_path / item for item in DEFAULT_ROOTS[:3])
    assert defaults[3] == Path(DEFAULT_ROOTS[3]).expanduser()
    absolute = tmp_path / "elsewhere"
    assert roots_from_config(tmp_path, {"paths": ["my/skills", str(absolute)]}) == (tmp_path / "my/skills", absolute)
    (tmp_path / "trefoil.toml").write_text('[skills]\npaths = ["team-skills"]\n', encoding="utf-8")
    assert roots_from_config(tmp_path) == (tmp_path / "team-skills",)


def test_roots_from_config_lists_every_problem(tmp_path):
    with pytest.raises(SkillsError) as info:
        roots_from_config(tmp_path, {"paths": "skills", "extra": 1})
    assert len(info.value.problems) == 2
