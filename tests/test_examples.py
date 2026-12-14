"""The example configuration in docs/examples loads cleanly through every module that reads it."""

import shutil
from pathlib import Path

from trefoil import guards, methods, planner, quick, report, routing, seats, skills
from trefoil.config import load_config, load_extension_table
from trefoil.effort import load_rules
from trefoil.governor import DEFAULT_FOLDER_PATTERN, load_governor_settings
from trefoil.power import load_max_hours
from trefoil.locks import load_lock_specs
from trefoil.resources import load_resource_settings

EXAMPLE = Path(__file__).resolve().parents[1] / "docs" / "examples" / "governor.toml"


def test_the_governor_example_config_is_valid_everywhere(root):
    shutil.copyfile(EXAMPLE, root / "trefoil.toml")
    config = load_config(root)
    settings = load_governor_settings(config)
    assert settings.groups == {"agents": "codex", "writers": "claude", "research": "gemini"}
    assert settings.seats == {"claude": "commander", "codex": "executor", "gemini": "writer"}
    assert len(settings.infer) == 2 and settings.write_effort and settings.log_lines == 200
    assert settings.folder_pattern == DEFAULT_FOLDER_PATTERN and settings.raise_parallel is False
    assert load_max_hours(root) == 24.0
    assert load_resource_settings(config).capacity("engine") == 1
    assert [spec.name for spec in load_lock_specs(config)] == ["engine", "gpu"]
    rules = load_rules(root)
    assert rules.lane("claude").max_effort == "high"
    assert planner.load_settings(root).critical_priority == 10
    guard_set = guards.load_guards(root, config)
    assert guard_set.settings.effort_streak == 5  # [effort] streak_limit feeds the effort-streak guard
    assert "engine-tasks-name-the-lock" in guard_set.names
    assert all(result.ok for result in guards.test_examples(guard_set.guards))
    assert seats.load_seats(config).lane_for("executor") == "codex"
    assert routing.load_policy(config).categories["tooling"] == ("codex", "claude")
    assert report.load_settings(root).every_minutes == 60
    assert report.load_settings(root).idle_minutes == 10
    assert config.lane("codex").requeue_on_quota is False
    assert config.lane("codex").fallback_lanes == ()
    assert "docs" in quick.load_settings(load_extension_table(root, "quick")).areas
    assert len(skills.roots_from_config(root)) == 2
    assert methods.load_methods(root).credit_budget == 200
