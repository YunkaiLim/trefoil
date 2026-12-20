"""The example configuration in docs/examples loads cleanly through every module that reads it."""

import shutil
import tomllib
from pathlib import Path

import pytest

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
    assert settings.groups_paused == {"agents": "hold"}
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


@pytest.mark.parametrize("lane", ["codex", "gemini_win", "gemini_wsl"])
def test_quota_resume_fragment_keeps_each_launcher_in_its_group(root, clock, lane):
    from test_quota_requeue import CopyQueue
    from test_wiring import wired

    fragment = EXAMPLE.with_name("quota-resume.toml").read_text(encoding="utf-8")
    # Supply existing adapters and group mappings entirely in the test folder.
    names = ("codex", "gemini_win", "gemini_wsl")
    assert set(tomllib.loads(fragment)["lanes"]) == set(names)
    for name in names:
        adapter = "gemini" if name.startswith("gemini") else "codex"
        header = f"[lanes.{name}]"
        fragment = fragment.replace(header, f'{header}\nadapter = "{adapter}"\nmax_parallel = 1')
    groups = {f"group_{name}": name for name in names}
    mappings = "\n".join(f'{group} = "{name}"' for group, name in groups.items())
    (root / "trefoil.toml").write_text(fragment + "\n[governor.groups]\n" + mappings, encoding="utf-8")
    config = load_config(root)
    assert config.lane(lane).requeue_on_quota and config.lane(lane).fallback_lanes == ()
    assert report.load_settings(root).idle_minutes == 10
    queue = CopyQueue(clock, {group: 1 for group in groups})
    group = f"group_{lane}"
    queue.add(1, "Running", group=group, started=clock(), root=root, label="sample")
    gov = wired(root, clock, queue, config)
    gov.tick("run")
    queue.logs[1] = "Individual quota reached. Resets in 139h10m18s."
    queue.finish(1, {"Failed": 1})
    assert not gov.tick("run").errors
    [args] = queue.adds
    assert args[args.index("--group") + 1] == group
    assert args[args.index("--delay") + 1] == str(139 * 3600 + 10 * 60 + 18)
    assert args[-1] == queue.tasks[1]["command"]
