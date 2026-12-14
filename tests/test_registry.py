"""The tool registry: states, approval, retirement, usage and review flags."""

import json
from pathlib import Path

import pytest

from trefoil.config import ConfigError
from trefoil.crystallizer.mining import mine
from trefoil.crystallizer.registry import DISABLED, ENABLED, PROPOSED, RETIRED, Registry, RegistryError
from trefoil.crystallizer.settings import CrystallizerSettings
from trefoil.crystallizer.transcripts import Action, Session, read_sessions
from trefoil.store import connect

FIXTURES = Path(__file__).parent / "fixtures" / "transcripts"
READ = "git_status_log_uv_run_pytest"
WRITE = "git_fetch_checkout_pull"


@pytest.fixture
def sessions():
    return read_sessions([FIXTURES])[0]


@pytest.fixture
def registry(config, clock):
    return Registry(config.db_path, config.state_dir / "tools", clock=clock)


@pytest.fixture
def filled(registry, sessions):
    registry.record(mine(sessions))
    registry.note_models(sessions)
    assert registry.get(READ).state == PROPOSED
    registry.approve(READ)
    return registry


def test_definition_of_done_fixtures_propose_a_tool_with_a_passing_replay_test(registry, sessions):
    recorded = registry.record(mine(sessions))
    assert len(recorded) >= 1
    assert all(item.new and item.replay.passed and item.tool.replay_passed for item in recorded)


def test_project_code_requires_approval(filled):
    assert (filled.get(READ).classification, filled.get(READ).state) == ("write", ENABLED)
    assert (filled.get(WRITE).classification, filled.get(WRITE).state) == ("write", PROPOSED)


def test_auto_enable_can_be_switched_off(registry, sessions):
    registry.record(mine(sessions), auto_enable_read_only=False)
    assert {tool.state for tool in registry.list()} == {PROPOSED}


def test_approve_disable_and_retire_move_a_tool_between_states(filled):
    assert filled.approve(WRITE).state == ENABLED
    assert filled.disable(WRITE).state == DISABLED
    assert filled.approve(WRITE).state == ENABLED
    assert filled.retire(WRITE).state == RETIRED
    with pytest.raises(RegistryError, match="retired"):
        filled.approve(WRITE)
    with pytest.raises(RegistryError, match="no tool named"):
        filled.get("nope")


def test_a_tool_whose_replay_fails_cannot_be_approved(filled, config):
    with connect(config.db_path) as conn:
        definition = json.loads(conn.execute("SELECT definition_json FROM tools WHERE name = ?", (WRITE,)).fetchone()[0])
        definition["steps"][2]["argv"][1] = "push"
        conn.execute("UPDATE tools SET definition_json = ? WHERE name = ?", (json.dumps(definition), WRITE))
    with pytest.raises(RegistryError, match="replay test fails"):
        filled.approve(WRITE)
    assert filled.get(WRITE).state == PROPOSED


def test_mining_again_updates_evidence_but_never_duplicates_or_revives(filled, sessions):
    filled.disable(READ)
    filled.retire(WRITE)
    again = filled.record(mine(sessions))
    assert [item.new for item in again] == [False, False]
    assert len(filled.list()) == 2
    assert filled.get(READ).state == DISABLED
    assert filled.get(WRITE).state == RETIRED


def test_a_name_clash_with_a_different_tool_gets_a_suffix(filled):
    other = [
        Session("claude", name, "fixture-model", (Action("git fetch upstream", True, ""), Action("git checkout main", True, ""), Action("git pull upstream main", True, "")), name)
        for name in ("one", "two", "three")
    ]
    (item,) = filled.record(mine(other))
    assert item.new and item.tool.name == WRITE + "_2"


def test_each_live_tool_is_exported_as_a_file_under_its_domain(filled, config):
    path = config.state_dir / "tools" / "git" / f"{WRITE}.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["state"] == PROPOSED and document["name"] == WRITE and document["classification"] == "write"
    filled.approve(WRITE)
    assert json.loads(path.read_text(encoding="utf-8"))["state"] == ENABLED
    filled.retire(WRITE)
    assert not path.exists()


def test_usage_is_counted(filled, clock):
    filled.record_use(READ)
    clock.advance(minutes=5)
    filled.record_use(READ)
    tool = filled.get(READ)
    assert tool.uses == 2 and tool.last_used_at == clock()


def test_savings_report_has_per_tool_rows_and_totals(filled):
    filled.record_use(READ)
    filled.record_use(READ)
    report = filled.savings()
    rows = {row["name"]: row for row in report["tools"]}
    read = rows[READ]
    assert read["saved_per_use"] == read["tokens_before"] - read["tokens_after"] > 0
    assert read["saved"] == 2 * read["saved_per_use"]
    assert read["would_have_saved"] == 5 * read["saved_per_use"]
    assert rows[WRITE]["saved"] == 0
    assert report["total_saved"] == read["saved"]
    assert report["total_would_have_saved"] == sum(row["would_have_saved"] for row in rows.values())
    assert "4 characters per token" in report["method"]


# -- review -------------------------------------------------------------------------


def kinds(flags):
    return sorted((flag.tool, flag.kind) for flag in flags)


def test_review_flags_enabled_tools_nobody_uses(filled, clock):
    assert filled.review() == []
    clock.advance(days=31)
    assert kinds(filled.review()) == [(READ, "unused")]  # the write tool is not enabled, so it cannot be unused
    filled.record_use(READ)
    assert filled.review() == []
    clock.advance(days=45)
    (flag,) = filled.review()
    assert flag.message == "last used 45 days ago"


def test_review_flags_a_tool_whose_steps_are_all_part_of_another(filled):
    part = [
        Session("codex", name, "fixture-model", (Action("git fetch origin", True, ""), Action("git checkout main", True, "")), name)
        for name in ("one", "two", "three")
    ]
    (item,) = filled.record(mine(part))
    assert item.tool.name == "git_fetch_checkout"
    assert [(flag.tool, flag.kind, flag.message) for flag in filled.review()] == [
        ("git_fetch_checkout", "duplicate", f"its steps are all part of {WRITE}")
    ]


def test_review_flags_tools_the_newest_model_no_longer_needs(filled):
    assert filled.model_stats()["fixture-claude-model-2"]["sessions"] == 1
    assert filled.review(superseded_min_sessions=5) == []  # one session of the new model proves nothing
    flags = filled.review(superseded_min_sessions=1)
    assert kinds(flags) == [(WRITE, "superseded")]
    assert "fixture-claude-model-2" in flags[0].message


def test_review_ignores_retired_tools(filled):
    filled.retire(WRITE)
    assert filled.review(superseded_min_sessions=1) == []


# -- settings -----------------------------------------------------------------------


def test_settings_defaults_and_overrides():
    assert CrystallizerSettings.from_table({}).mining.min_occurrences == 3
    settings = CrystallizerSettings.from_table({"transcripts": ["logs"], "min_sessions": 3, "auto_enable_read_only": False})
    assert (settings.transcripts, settings.min_sessions, settings.auto_enable_read_only) == (("logs",), 3, False)


@pytest.mark.parametrize(
    "table, problem",
    [
        ({"nope": 1}, "unknown key 'nope'"),
        ({"transcripts": "logs"}, "transcripts must be a list of paths"),
        ({"min_sessions": 0}, "min_sessions must be a whole number of at least 1"),
        ({"auto_enable_read_only": "yes"}, "auto_enable_read_only must be true or false"),
        ({"min_steps": 1}, "min_steps must be at least 2"),
        ({"min_steps": 4, "max_steps": 3}, "max_steps must not be smaller than min_steps"),
    ],
)
def test_settings_problems_are_reported(table, problem):
    with pytest.raises(ConfigError) as caught:
        CrystallizerSettings.from_table(table)
    assert any(problem in item for item in caught.value.problems)


def test_plain_readers_still_auto_enable(registry):
    sessions = [Session("codex", str(i), "fixture", (Action("git status", True, ""),
                Action("git log", True, "")), str(i)) for i in range(3)]
    item, = registry.record(mine(sessions))
    assert item.tool.state == ENABLED and item.tool.classification == "read-only"
