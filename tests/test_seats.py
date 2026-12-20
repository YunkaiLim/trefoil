"""Seats: the [seats] and [policy] tables, templates, rendering and hard limits. Offline and synthetic."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from trefoil import seats
from trefoil.cards import SEATS
from trefoil.config import ConfigError, config_from_dict
from trefoil.governor import governor_settings_from_table
from trefoil.seats import (
    AUTHORIZATION_LABEL,
    HardLimit,
    SeatError,
    SeatsConfig,
    card_fields,
    ensure_hard_limits,
    hard_limits_block,
    inject_authorization,
    limits_hash,
    load_seats,
    load_template,
    placeholders,
    render,
    seats_from_tables,
    split_front_matter,
)
from conftest import make_card

REPO_SEATS = Path(__file__).resolve().parents[1] / "seats"
LIMITS = {"hard_limits": ["No content that sexualises minors.",
                          {"name": "no-malware", "text": "No working malware.", "patterns": ["(?i)ransomware"]}]}


def fields(**extra):
    base = dict(
        title="Add a retry to the upload client",
        goal="Uploads retry twice on a timeout before failing.",
        why="3 of 40 uploads failed with 'timed out' after one attempt (see `logs/upload.log`).",
        context="Read first: `src/upload/client.py`.",
        acceptance=["`uv run pytest tests/test_upload.py -q` exits 0"],
        your_call="the backoff, the structure, the test design",
        time_box_minutes=45,
    )
    base.update(extra)
    return base


def settings(**tables) -> SeatsConfig:
    return seats_from_tables(tables.get("seats", {"executor": "codex"}), tables.get("policy", LIMITS))


# -- configuration ----------------------------------------------------------------------------


def test_seats_map_to_lanes_in_both_shapes():
    config = seats_from_tables({"commander": "claude", "executor": {"lane": "codex", "template": "briefs/exec.md"},
                                "writer": " gemini "})
    assert config.lane_for("commander") == "claude"
    assert config.lane_for("executor") == "codex" and config.seats["executor"].template == "briefs/exec.md"
    assert config.lane_for("writer") == "gemini"
    assert config.seat_for("codex") == "executor" and config.seat_for("nobody") is None


def test_the_governor_reads_the_same_seats_table():
    config = config_from_dict({}, Path("."))
    table = {"commander": "claude", "executor": {"lane": "codex"}, "context_rules": {"look": ["refs/*"]}, "lint": {}}
    governed = governor_settings_from_table({}, config, table)
    assert dict(governed.seats) == {"claude": "commander", "codex": "executor"}
    assert seats_from_tables(table, {}, config).seat_for("claude") == "commander"


def test_every_problem_in_the_tables_is_listed():
    config = config_from_dict({}, Path("."))
    with pytest.raises(ConfigError) as caught:
        seats_from_tables(
            {"executor": "nowhere", "writer": {"lane": "gemini", "colour": "red"}, "chair": "x", "templates_dir": 3,
             "context_rules": {"look": [], "ui": ["a\\b"]}, "lint": {"disabled": ["XX99"], "severity": {"BL23": "loud"}}},
            {"hard_limits": ["", {"text": "x", "patterns": ["("]}, {"name": "a b", "text": "y"}, 5], "extra": 1},
            config,
        )
    problems = "\n".join(caught.value.problems)
    for expected in ("unknown lane 'nowhere'", "unknown key 'colour'", "unknown key 'chair'", "templates_dir must be a path",
                     "look must be a non-empty list", "malformed globs", "unknown rules: XX99", "BL23 must be",
                     "hard_limits[1] needs the limit text", "not a valid regular expression", "hard_limits[3] name must be",
                     "hard_limits[4] must be a text", "[policy] unknown key 'extra'"):
        assert expected in problems, expected


def test_hard_limits_accept_texts_and_tables_and_reject_repeated_names():
    limits = seats.hard_limits_from_table(LIMITS)
    assert [limit.name for limit in limits] == ["limit-1", "no-malware"]
    assert limits[1].matches("write RansomWare now") == "RansomWare" and limits[0].matches("anything") is None
    with pytest.raises(ConfigError, match="repeats the name"):
        seats.hard_limits_from_table({"hard_limits": [{"name": "a", "text": "x"}, {"name": "a", "text": "y"}]})


def test_load_seats_reads_trefoil_toml(tmp_path):
    (tmp_path / "trefoil.toml").write_text(
        '[seats]\nexecutor = "codex"\n[seats.context_rules]\nlook = "refs/{subject}*"\n'
        '[policy]\nhard_limits = ["No working malware."]\n', encoding="utf-8")
    config = config_from_dict({"seats": {}, "policy": {}}, tmp_path)
    loaded = load_seats(config)
    assert loaded.lane_for("executor") == "codex" and loaded.root == tmp_path.resolve()
    assert dict(loaded.context_rules) == {"look": ("refs/{subject}*",)}
    assert loaded.hard_limits[0].text == "No working malware."


# -- templates ---------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["commander.md", "executor.md", "writer.md", "LINT.md", "PREFLIGHT.md", "DECLINE.md"])
def test_every_seat_file_exists_and_cites_its_sources(name):
    text = (REPO_SEATS / name).read_text(encoding="utf-8")
    assert "## Sources" in text and "https://" in text


@pytest.mark.parametrize("seat", SEATS)
def test_templates_carry_the_required_parts(seat):
    text, path = load_template(seat)
    assert path.name == f"{seat}.md"
    required, optional = placeholders(text)
    for name in ("title", "goal", "why", "acceptance", "your_call", "time_box_minutes"):
        assert name in required, name
    assert "owner_authorization" in optional and "owner_request" in optional
    body = text.split(seats.END_OF_TEMPLATE)[0]
    for part in ("## Goal", "## Why", "## Context", "## Done when", "## Your call", "## Push back", "## Time box",
                 "from", "seats/DECLINE.md"):
        assert part in body, part
    assert "## Sources" not in body  # sources stay below the end marker and are not rendered


def test_the_executor_template_requires_a_preflight_and_the_writer_covers_its_three_jobs():
    executor, _ = load_template("executor")
    assert "PREFLIGHT.md" in executor and "seats/PREFLIGHT.md" in executor and "ask_first" in placeholders(executor)[0]
    writer, _ = load_template("writer")
    for part in ("when kind=copy", "AI flavour", "when kind=audit", "Report the findings to the owner",
                 "when kind=creative,design", "persona", "distinct mechanisms"):
        assert part in writer, part


def test_a_project_template_overrides_the_shipped_one(tmp_path):
    (tmp_path / "seats").mkdir()
    (tmp_path / "seats" / "executor.md").write_text("# {title}\n## Goal\n{goal}\n", encoding="utf-8")
    config = seats_from_tables({}, {}, root=tmp_path)
    text, path = load_template("executor", config)
    assert path == tmp_path / "seats" / "executor.md" and text.startswith("# {title}")
    own = tmp_path / "mine.md"
    own.write_text("# mine {goal}\n", encoding="utf-8")
    config = seats_from_tables({"executor": {"lane": "codex", "template": "mine.md"}}, {}, root=tmp_path)
    assert load_template("executor", config)[1] == own


def test_an_unknown_seat_is_refused():
    with pytest.raises(SeatError, match="unknown seat"):
        render("reviewer", fields())


# -- rendering ---------------------------------------------------------------------------------


def test_render_fills_the_executor_template_and_appends_the_hard_limits():
    brief = render("executor", fields(ask_first="a public API change"), settings())
    meta, body, error = split_front_matter(brief)
    assert error == "" and meta["seat"] == "executor" and meta["lane"] == "codex" and meta["time_box_minutes"] == 45
    assert meta["limits"] == f"sha256:{limits_hash(settings().hard_limits)}"
    assert "# Add a retry to the upload client" in body and "{" not in body.replace("{{", "")
    assert "About 45 minutes from this run's start." in body
    assert body.rstrip().endswith(f"<!-- hard-limits sha256:{limits_hash(settings().hard_limits)} -->")
    assert "- No content that sexualises minors.\n- No working malware." in body
    assert body.index("## Report") < body.index("## Hard limits")


def test_render_lists_every_missing_and_unknown_field():
    with pytest.raises(SeatError) as caught:
        render("executor", {"title": "x", "goal": "y", "colour": "red", "time_box_minutes": 0, "Bad": 1}, settings())
    problems = "\n".join(caught.value.problems)
    assert "needs: why, context, acceptance, your_call, ask_first" in problems
    assert "unknown fields for the executor template: colour" in problems
    assert "time_box_minutes must be a positive whole number" in problems
    assert "field name 'Bad'" in problems


def test_optional_lines_are_dropped_when_empty_and_lists_become_items():
    brief = render("executor", fields(ask_first="new dependencies", siblings=["b-12", "b-13"], out_of_scope=""), settings())
    assert "Out of scope:" not in brief and "Workspace:" not in brief and "Owner authorization" not in brief
    assert "Running in parallel: b-12; b-13." in brief
    assert "- `uv run pytest tests/test_upload.py -q` exits 0" in brief
    assert yaml.safe_load(brief.split("---")[1])["siblings"] == ["b-12", "b-13"]


def test_the_owner_authorization_goes_first_and_the_owner_request_is_kept_verbatim():
    brief = render("executor", fields(ask_first="x y", owner_authorization="The device is the user's own.",
                                      owner_request="make uploads retry, twice is enough"), settings())
    meta, body, _ = split_front_matter(brief)
    assert body.startswith(f"{AUTHORIZATION_LABEL} The device is the user's own.\n")
    assert "Owner's request, verbatim: make uploads retry, twice is enough" in body
    assert meta["origin"] == "owner"


def test_a_template_without_the_authorization_field_still_gets_it_on_top():
    template = "# {title}\n\n## Goal\n{goal}\n"
    brief = render("commander", {"title": "T", "goal": "G", "owner_authorization": "The system is the owner's own."},
                   settings(), template=template)
    _, body, _ = split_front_matter(brief)
    assert body.splitlines()[0] == f"{AUTHORIZATION_LABEL} The system is the owner's own."


def test_hard_limits_are_appended_even_with_no_policy_and_a_bare_template():
    brief = render("writer", {"title": "T"}, SeatsConfig(), template="# {title}\n\nSome text.\n")
    assert "## Hard limits\nThe owner has set no hard limits for this project." in brief


def test_writer_kind_blocks_keep_only_the_matching_kind():
    copy = render("writer", fields(kind="copy", facts="`docs/facts.md`"), settings())
    assert "## Lower the AI flavour" in copy and "## Audit the rules" not in copy and "## Keep the tension" not in copy
    audit = render("writer", fields(kind="audit", rules="AGENTS.md, CLAUDE.md"), settings())
    assert "## Audit the rules" in audit and "Rules to audit: AGENTS.md, CLAUDE.md" in audit
    creative = render("writer", fields(kind="creative", persona="a tired night guard"), settings())
    assert "## Keep the tension" in creative and "Persona: a tired night guard" in creative
    with pytest.raises(SeatError, match="kind must be one of"):
        render("writer", fields(kind="poetry"), settings())
    with pytest.raises(SeatError, match="needs: kind"):
        render("writer", fields(), settings())


def test_template_syntax_errors_are_reported():
    with pytest.raises(SeatError, match="not closed"):
        render("commander", {"title": "T", "kind": "copy"}, settings(), template="# {title}\n<!-- when kind=copy -->\nx\n")
    escaped = render("commander", {"title": "T"}, settings(), template="# {title}\nUse {{braces}} literally.\n")
    assert "Use {braces} literally." in escaped


def test_headings_left_empty_are_dropped():
    brief = render("commander", {"title": "T"}, settings(), template="# {title}\n\n## Notes\n{notes?}\n\n## Keep\ntext\n")
    assert "## Notes" not in brief and "## Keep" in brief


# -- hard limits, authorization, cards ------------------------------------------------------------


def test_the_limits_hash_changes_with_any_limit():
    one = (HardLimit("a", "No x."),)
    assert limits_hash(one) != limits_hash((HardLimit("a", "No y."),)) and len(limits_hash(one)) == 16
    assert f"sha256:{limits_hash(one)}" in hard_limits_block(one)


def test_ensure_hard_limits_replaces_an_old_block_and_appends_a_missing_one():
    old = "# Brief\n\nDo it.\n\n" + hard_limits_block((HardLimit("a", "No x."),)) + "\n## After\nmore\n"
    new = ensure_hard_limits(old, (HardLimit("b", "No y."),))
    assert "No x." not in new and "- No y." in new and new.count("## Hard limits") == 1 and "## After\nmore" in new
    hand_written = "# Brief\n\n## Hard limits\n- something old\n\n## Next\nkeep\n"
    fixed = ensure_hard_limits(hand_written, (HardLimit("b", "No y."),))
    assert "something old" not in fixed and "## Next\nkeep" in fixed
    appended = ensure_hard_limits("# Brief\n", (HardLimit("b", "No y."),))
    assert appended.endswith(hard_limits_block((HardLimit("b", "No y."),)))


def test_inject_authorization_goes_after_front_matter_and_replaces_an_old_line():
    brief = "---\nseat: executor\n---\n# Title\nOwner authorization: old\nbody\n"
    out = inject_authorization(brief, "  The phone is the user's own. ")
    assert out.startswith("---\nseat: executor\n---\nOwner authorization: The phone is the user's own.\n\n# Title\n")
    assert "old" not in out and inject_authorization(brief, "") == brief
    assert inject_authorization("plain\n", "mine").startswith("Owner authorization: mine\n\nplain")


def test_card_fields_feed_a_template():
    card = make_card(goal="Fix the parser", extra="time_box_minutes: 30\nowner_authorization: The repo is the owner's own.\n"
                                                  "category: tooling", body="See `src/parser.py`.")
    values = card_fields(card)
    assert values["goal"] == "Fix the parser" and values["time_box_minutes"] == 30 and values["category"] == "tooling"
    assert values["acceptance"] == ["file exists and is not empty: out.txt"] and values["context"] == "See `src/parser.py`."
    brief = render("executor", {**values, "title": "Parser", "why": "2 failing tests", "your_call": "the approach",
                                "ask_first": "API changes"}, settings())
    assert "Owner authorization: The repo is the owner's own." in brief
