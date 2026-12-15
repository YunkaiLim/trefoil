"""The parts of `trefoil init --governor` that need no command line: reading the queue, guessing
lanes, suggesting limits and writing the file. Offline: a fake queue and fake readings.

This file imports nothing that needs psutil, so it also runs with ``--noconftest``."""

import json
import tomllib
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from trefoil import onboarding
from trefoil.config import config_from_dict
from trefoil.executors.pueue import PueueClient

FIXTURES = Path(__file__).parent / "fixtures" / "init_governor"
STATUS = (FIXTURES / "pueue-status.json").read_text(encoding="utf-8")


@dataclass(frozen=True)
class Gpu:  # the fields of trefoil.hardware.base.GpuReading that init reads
    index: int
    name: str
    vram_used_mb: float
    vram_total_mb: float


@dataclass(frozen=True)
class Reading:  # the fields of trefoil.hardware.base.HardwareReading that init reads
    ram_total_mb: float
    ram_free_mb: float
    gpus: tuple = ()
    gpu_note: str = ""


def fake_run(stdout=STATUS, returncode=0, raises=None):
    calls = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        assert argv[1:] == ["status", "--json"], f"init may only read the queue, not run {argv}"
        if raises:
            raise raises
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="daemon not running" if returncode else "")

    run.calls = calls
    return run


def groups_by_name():
    groups, note = onboarding.read_queue(PueueClient(run=fake_run()))
    assert note == ""
    return {group.name: group for group in groups}


# -- reading the queue ------------------------------------------------------------------------


def test_read_queue_counts_tasks_and_keeps_every_group():
    groups = groups_by_name()
    assert sorted(groups) == ["codex", "default", "render-farm", "writers"]
    assert groups["codex"].tasks == {"Stashed": 1, "Running": 1}
    assert groups["codex"].parallel == 2
    assert groups["default"].tasks == {}
    assert groups["writers"].status == "Paused"
    assert groups["render-farm"].parallel == 0
    assert groups["codex"].describe() == "2 tasks (1 running, 1 stashed), parallel 2"
    assert groups["render-farm"].describe() == "1 task (1 stashed), parallel unlimited"
    assert groups["writers"].describe() == "3 tasks (1 queued, 2 stashed), parallel 1, group paused"


def test_read_queue_guesses_from_the_name_and_from_the_commands():
    groups = groups_by_name()
    assert (groups["codex"].guess, groups["codex"].guess_why) == ("codex", "the group has the lane's name")
    assert groups["writers"].guess == "claude"
    assert groups["writers"].guess_why == "2 of its 3 task commands call claude"
    assert groups["render-farm"].guess is None
    assert groups["default"].guess is None


def test_a_queue_that_cannot_be_read_gives_a_note_and_no_groups():
    groups, note = onboarding.read_queue(PueueClient(run=fake_run(raises=FileNotFoundError())))
    assert groups == ()
    assert note == "pueue status could not be read: pueue not found"
    groups, note = onboarding.read_queue(PueueClient(run=fake_run(returncode=2)))
    assert groups == ()
    assert "failed with exit code 2: daemon not running" in note
    groups, note = onboarding.read_queue(PueueClient(run=fake_run(stdout='{"tasks": {}, "groups": {}}')))
    assert (groups, note) == ((), "pueue status shows no groups")


def test_guess_lane_needs_a_clear_sign():
    assert onboarding.guess_lane("gemini-research", []) == ("gemini", "the group name contains 'gemini'")
    assert onboarding.guess_lane("Claude", []) == ("claude", "the group has the lane's name")
    assert onboarding.guess_lane("claude-vs-codex", []) == (None, "")  # two lanes named: no guess
    assert onboarding.guess_lane("codexy", []) == (None, "")
    tie = ["codex exec a", "claude -p b"]
    assert onboarding.guess_lane("agents", tie) == (None, "")
    assert onboarding.guess_lane("agents", ["/usr/local/bin/codex exec x", "codex exec y", "make"]) == (
        "codex", "2 of its 3 task commands call codex")
    assert onboarding.guess_lane("agents", ["python codex_helper.py", "my-codex run"]) == (None, "")


def test_find_clis_uses_the_adapters_lookup():
    class Adapter:
        def __init__(self, command, path):
            self.command, self._path = command, path

        def find(self):
            return self._path

    clis = onboarding.find_clis({"claude": Adapter(("claude", "-p"), "/bin/claude"), "codex": Adapter(("codex",), None)})
    assert [(cli.lane, cli.command, cli.path) for cli in clis] == [
        ("claude", "claude", "/bin/claude"), ("codex", "codex", None), ("gemini", "gemini", None)]


# -- limits -----------------------------------------------------------------------------------


def limits_of(reading, note=""):
    limits, summary = onboarding.suggest_limits(reading, note)
    return {limit.key: limit for limit in limits}, summary


def test_ram_floor_is_a_share_of_ram_within_bounds():
    for total, expected in ((32_768, 4608), (8_192, 2048), (131_072, 8192), (3_000, 1024)):
        limits, _ = limits_of(Reading(ram_total_mb=total, ram_free_mb=total))
        assert limits["ram_free_mb_min"].value == expected, total
    limits, summary = limits_of(Reading(ram_total_mb=32_768, ram_free_mb=20_480))
    assert limits["ram_free_mb_min"].why == ("keeps 4.5 GB of the 32 GB free for the desktop and the tasks already "
                                             "running (15 % of RAM, between 2 and 8 GB)")
    assert summary == "RAM 32 GB (20 GB free now); GPU: no GPU"


def test_ram_floor_says_when_the_machine_is_already_below_it():
    limits, _ = limits_of(Reading(ram_total_mb=16_384, ram_free_mb=1_024))
    assert limits["ram_free_mb_min"].why.endswith("only 1 GB is free now, so nothing would start yet")


def test_vram_ceiling_uses_the_smallest_card_and_names_a_busy_one():
    one = Reading(ram_total_mb=32_768, ram_free_mb=20_000, gpus=(Gpu(0, "Card A", 1_000, 24_576),))
    limits, summary = limits_of(one)
    assert limits["gpu_vram_used_mb_max"].value == 20_736
    assert "85 % of the card (24 GB)" in limits["gpu_vram_used_mb_max"].why
    assert summary.endswith("GPU: Card A 24 GB")
    two = Reading(ram_total_mb=32_768, ram_free_mb=20_000,
                  gpus=(Gpu(0, "Card A", 23_000, 24_576), Gpu(1, "Card B", 500, 8_192)))
    limits, _ = limits_of(two)
    assert limits["gpu_vram_used_mb_max"].value == 6_912
    assert "85 % of the smallest card (8 GB)" in limits["gpu_vram_used_mb_max"].why
    assert limits["gpu_vram_used_mb_max"].why.endswith("GPU 0 already uses 22.5 GB, so GPU work would wait")


def test_no_gpu_and_no_reading_mean_not_checked():
    limits, _ = limits_of(Reading(ram_total_mb=8_192, ram_free_mb=4_000, gpu_note="nvidia-smi not found"))
    assert limits["gpu_vram_used_mb_max"].value == 0
    assert limits["gpu_vram_used_mb_max"].why == "no GPU reading (nvidia-smi not found): VRAM is not checked"
    limits, summary = limits_of(None, "ModuleNotFoundError: No module named 'psutil'")
    assert limits["ram_free_mb_min"].value == 0
    assert limits["gpu_vram_used_mb_max"].value == 0
    assert limits["cpu_avg_percent_max"].value == 85
    assert summary == "hardware could not be read: ModuleNotFoundError: No module named 'psutil'"


# -- choosing lanes ---------------------------------------------------------------------------


def test_parse_maps():
    mapping, problems = onboarding.parse_maps(["codex=codex", "writers = Claude", "default=-"])
    assert mapping == {"codex": "codex", "writers": "claude", "default": None}
    assert problems == []
    _, problems = onboarding.parse_maps(["writers", "=codex", "a=fake", "b\tc=codex"])
    assert len(problems) == 4
    assert "the lane must be one of claude, codex, gemini" in problems[2]


def test_choose_lanes_without_a_person_takes_no_guess():
    groups = list(groups_by_name().values())
    assert onboarding.choose_lanes(groups, {"writers": "claude", "elsewhere": "gemini"}, None) == {
        "writers": "claude", "elsewhere": "gemini"}


def test_choose_lanes_asks_each_group_and_takes_enter_as_the_guess():
    groups = [groups_by_name()[name] for name in ("codex", "default", "render-farm", "writers")]
    answers = iter(["", "", "codex-ish", "gemini", "-"])
    prompts = []

    def ask(prompt):
        prompts.append(prompt)
        return next(answers)

    chosen = onboarding.choose_lanes(groups, {}, ask)
    assert chosen == {"codex": "codex", "default": None, "render-farm": "gemini", "writers": None}
    assert "Enter = codex (the group has the lane's name)" in prompts[0]
    assert "Enter = leave it ungoverned" in prompts[1]
    assert prompts[3] == "  'codex-ish' is not a lane; type claude, codex, gemini or -: "
    assert len(prompts) == 5


# -- writing ----------------------------------------------------------------------------------


def findings(groups=None, reading=Reading(ram_total_mb=32_768, ram_free_mb=20_000, gpus=(Gpu(0, "Card A", 1_000, 24_576),))):
    limits, summary = onboarding.suggest_limits(reading)
    clis = (onboarding.CliFinding("claude", "claude", "/opt/bin/claude"),
            onboarding.CliFinding("codex", "codex", "/opt/bin/codex"),
            onboarding.CliFinding("gemini", "gemini", None))
    return onboarding.Findings(groups=tuple((groups or groups_by_name()).values()), queue_note="", clis=clis,
                               limits=limits, hardware_note=summary)


def load(text, tmp_path):
    data = tomllib.loads(text)
    return data, config_from_dict(data, tmp_path)


def test_render_config_is_valid_toml_with_reasons(tmp_path):
    text = onboarding.render_config(findings(), {"codex": "codex", "default": None})
    data, config = load(text, tmp_path)
    assert data["governor"]["groups"] == {"codex": "codex"}
    assert data["lanes"] == {"codex": {"adapter": "codex", "max_parallel": 2}}
    assert config.lanes["codex"].max_parallel == 2
    thresholds = data["hardware"]["thresholds"]
    assert thresholds == {"cpu_percent": 0, "ram_percent": 0, "gpu_vram_percent": 0, "ram_free_mb_min": 4608,
                          "gpu_vram_used_mb_max": 20736, "cpu_avg_percent_max": 85}
    assert config.thresholds.ram_free_mb_min == 4608
    assert text.startswith("# Starter trefoil.toml for governor mode")
    assert "First step: `trefoil gov shadow --once`" in text
    assert "# codex found at /opt/bin/codex" in text
    assert "# gemini: gemini not found on PATH; no queue group feeds it yet" in text
    assert "# claude: claude found at /opt/bin/claude; no queue group feeds it yet" in text
    assert "# default: left ungoverned, as you chose; 0 tasks, parallel 1" in text
    assert ('# writers = "claude"  # a guess (2 of its 3 task commands call claude): remove the first # to govern it'
            in text)
    assert '# render-farm: not governed; add render-farm = "<lane>" to govern it' in text
    assert "max_parallel = 2  # the parallel setting of its queue group now" in text


def test_an_uncommented_guess_is_valid(tmp_path):
    text = onboarding.render_config(findings(), {})
    edited = text.replace('# writers = "claude"', 'writers = "claude"')
    data, _ = load(edited, tmp_path)
    assert data["governor"]["groups"] == {"writers": "claude"}
    assert "lanes" not in data  # no lane chosen: the built-in lanes keep their defaults


def test_unlimited_or_unknown_parallel_gives_a_cap_of_one(tmp_path):
    text = onboarding.render_config(findings(), {"render-farm": "gemini", "not-seen": "claude"})
    data, _ = load(text, tmp_path)
    assert data["lanes"]["gemini"]["max_parallel"] == 1
    assert data["lanes"]["claude"]["max_parallel"] == 1
    assert "max_parallel = 1  # one at a time until you raise it" in text
    assert 'not-seen = "claude"  # not in pueue status (named with --map)' in text


def test_odd_group_names_are_quoted_and_comments_stay_on_one_line(tmp_path):
    odd = {name: onboarding.GroupFinding(name=name, parallel=1) for name in ('my group', 'a"b', "naïve")}
    text = onboarding.render_config(findings(groups=odd), {"my group": "codex", 'a"b': "claude"})
    data, _ = load(text, tmp_path)
    assert data["governor"]["groups"] == {"my group": "codex", 'a"b': "claude"}
    assert '# "naïve": not governed' in text
    weird = onboarding.Findings(groups=(), queue_note="pueue status could not be read: bad\nline", clis=(),
                                limits=(), hardware_note="x\ry")
    text = onboarding.render_config(weird, {})
    assert "# pueue status could not be read: bad line" in text
    assert "# read now: x y" in text
    tomllib.loads(text)


def test_without_a_reading_the_percent_thresholds_stay(tmp_path):
    text = onboarding.render_config(findings(reading=None), {})
    data, config = load(text, tmp_path)
    assert data["hardware"]["thresholds"] == {"cpu_percent": 0, "ram_free_mb_min": 0, "gpu_vram_used_mb_max": 0,
                                              "cpu_avg_percent_max": 85}
    assert config.thresholds.ram_percent == 90.0  # the default stays while RAM has no absolute limit
    assert json.loads(json.dumps(data))  # plain data, nothing odd
