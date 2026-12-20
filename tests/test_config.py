from datetime import datetime, timedelta, timezone

import pytest

from trefoil.config import ConfigError, config_from_dict, find_root, load_config


def test_missing_file_gives_defaults(root):
    config = load_config(root)
    assert dict(config.limits) == {"gpu-heavy": 1, "browser": 1, "cpu-heavy": 1, "light": 4}
    assert sorted(config.lanes) == ["claude", "codex", "gemini"]
    assert config.lanes["codex"].adapter == "codex"
    assert config.lanes["codex"].quota is None
    assert config.thresholds.gpu_vram_percent == 90.0
    assert config.estimate("gpu-heavy").gpu_vram_mb == 1024.0
    assert config.source is None
    assert config.db_path == root / ".trefoil" / "state.sqlite"


def test_file_overrides_are_read(root):
    (root / "trefoil.toml").write_text(
        """
[limits]
light = 8
gpu-heavy = 2

[hardware.thresholds]
gpu_temperature_c = 80
ram_percent = 75.5

[hardware.estimates.gpu-heavy]
gpu_vram_mb = 8000
ram_mb = 4000

[scheduler]
max_attempts = 3
poll_seconds = 0.5

[lanes.claude]
role = "design-review"
model = "some-model"
command = ["claude", "-p"]

[lanes.claude.quota]
window_minutes = 300
anchor = 2026-01-05T00:00:00+08:00
budget_minutes = 120

[lanes.local]
adapter = "fake"
role = "explorer"
""",
        encoding="utf-8",
    )
    config = load_config(root)
    assert config.limits["light"] == 8 and config.limits["gpu-heavy"] == 2 and config.limits["browser"] == 1
    assert config.thresholds.gpu_temperature_c == 80.0 and config.thresholds.ram_percent == 75.5
    assert config.estimate("gpu-heavy").gpu_vram_mb == 8000.0
    assert (config.max_attempts, config.poll_seconds) == (3, 0.5)
    claude = config.lanes["claude"]
    assert (claude.role, claude.model, claude.command) == ("design-review", "some-model", ("claude", "-p"))
    assert claude.quota.window_minutes == 300.0
    assert claude.quota.anchor == datetime(2026, 1, 5, tzinfo=timezone(timedelta(hours=8)))
    assert (claude.quota.default_job_minutes, claude.quota.backfill_minutes) == (15.0, 30.0)
    assert config.lanes["local"].adapter == "fake"
    assert config.source == root / "trefoil.toml"


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"limits": {"huge": 1}}, "unknown resource class 'huge'"),
        ({"limits": {"light": -1}}, "light must be a whole number"),
        ({"limits": {"light": True}}, "light must be a whole number"),
        ({"hardware": {"thresholds": {"cpu": 50}}}, "unknown key 'cpu'"),
        ({"hardware": {"fans": {}}}, "[hardware] unknown key 'fans'"),
        ({"lanes": {"local": {"role": "x"}}}, "adapter must be one of"),
        ({"lanes": {"claude": {"command": "claude -p"}}}, "command must be a list"),
        ({"lanes": {"claude": {"quota": {"window_minutes": 300}}}}, "anchor is required"),
        (
            {"lanes": {"claude": {"quota": {"window_minutes": 300, "budget_minutes": 60, "anchor": "2026-01-05T00:00:00"}}}},
            "anchor must be a date-time with a UTC offset",
        ),
        ({"scheduler": {"max_attempts": 0}}, "max_attempts must be"),
        ({"telemetry": {}}, "unknown section [telemetry]"),
    ],
)
def test_bad_configuration_is_rejected_with_a_reason(root, data, expected):
    with pytest.raises(ConfigError) as caught:
        config_from_dict(data, root)
    assert expected in str(caught.value)


def test_broken_toml_is_a_config_error(root):
    (root / "trefoil.toml").write_text("[limits\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(root)


def test_root_discovery(root, monkeypatch):
    nested = root / "a" / "b"
    nested.mkdir(parents=True)
    (root / "trefoil.toml").write_text("", encoding="utf-8")
    monkeypatch.delenv("TREFOIL_PROJECT", raising=False)
    assert find_root(start=nested) == root.resolve()
    assert find_root(start=nested, explicit=nested) == nested.resolve()
    monkeypatch.setenv("TREFOIL_PROJECT", str(nested))
    assert find_root(start=root) == nested.resolve()


# -- v1.1: absolute limits, hardware settings, extension tables -------------


def test_absolute_limits_default_off_and_are_read(root):
    defaults = load_config(root)
    thresholds = defaults.thresholds
    assert (thresholds.ram_free_mb_min, thresholds.gpu_vram_used_mb_max) == (0.0, 0.0)
    assert (thresholds.cpu_avg_percent_max, thresholds.disk_free_mb_min) == (0.0, 0.0)
    assert (defaults.hardware.gpu_probe, defaults.hardware.cpu_samples, defaults.hardware.disk_path) == ("nvml", 3, "")
    assert defaults.disk_path == root.resolve()

    (root / "trefoil.toml").write_text(
        """
[hardware]
gpu_probe = "nvidia-smi"
cpu_samples = 5
disk_path = "data"

[hardware.thresholds]
ram_free_mb_min = 8192
gpu_vram_used_mb_max = 6000
cpu_avg_percent_max = 85
disk_free_mb_min = 2048
gpu_vram_percent = 0
""",
        encoding="utf-8",
    )
    config = load_config(root)
    thresholds = config.thresholds
    assert (thresholds.ram_free_mb_min, thresholds.gpu_vram_used_mb_max) == (8192.0, 6000.0)
    assert (thresholds.cpu_avg_percent_max, thresholds.disk_free_mb_min) == (85.0, 2048.0)
    assert thresholds.gpu_vram_percent == 0.0 and thresholds.ram_percent == 90.0
    assert (config.hardware.gpu_probe, config.hardware.cpu_samples) == ("nvidia-smi", 5)
    assert config.disk_path == root.resolve() / "data"


def test_every_bad_hardware_setting_is_reported_at_once(root):
    data = {"hardware": {"gpu_probe": "amd", "cpu_samples": 0, "disk_path": 5, "fans": 2,
                         "thresholds": {"cpu_avg_percent_max": 150, "ram_free_mb_min": -1}}}
    with pytest.raises(ConfigError) as caught:
        config_from_dict(data, root)
    assert sorted(caught.value.problems) == sorted([
        "[hardware] unknown key 'fans'",
        "[hardware.thresholds] ram_free_mb_min must be a number of 0 or more",
        "[hardware.thresholds] cpu_avg_percent_max must be between 0 and 100",
        "[hardware] gpu_probe must be one of nvml, nvidia-smi, rocm-smi, none, auto (got 'amd')",
        "[hardware] cpu_samples must be a whole number of 1 or more",
        "[hardware] disk_path must be a path",
    ])


def test_v11_extension_tables_are_left_to_their_modules(root):
    from trefoil.config import load_extension_table

    names = ("governor", "resources", "effort", "guards", "seats", "policy", "routing", "report", "methods", "skills")
    config_from_dict({name: {"anything": 1} for name in names}, root)
    (root / "trefoil.toml").write_text('[governor]\nmode = "shadow"\n\n[policy]\nhard_limits = ["x"]\n', encoding="utf-8")
    assert load_extension_table(root, "governor") == {"mode": "shadow"}
    assert load_extension_table(root, "policy") == {"hard_limits": ["x"]}
    assert load_extension_table(root, "routing") == {}
