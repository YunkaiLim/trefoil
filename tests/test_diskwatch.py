"""Disk growth per running task and free space per drive: read-only, offline, with fakes."""

import json
from collections import namedtuple
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from trefoil import diskwatch
from trefoil.config import ConfigError
from trefoil.diskwatch import MB, Growth, Sample
from trefoil.governor import governor_settings_from_table
from trefoil.timeutil import to_iso
from trefoil.wiring import compose_report

from conftest import make_config
from test_governor import FakePueue, folder, governor, reading

Usage = namedtuple("Usage", "total used free")


class Sizes:
    """Stands in for ``diskwatch.measure``: the size of each task folder is whatever the test says."""

    def __init__(self, **megabytes: float):
        self.megabytes = dict(megabytes)
        self.calls = 0

    def __call__(self, folder: Path, entries: int) -> tuple[float, bool]:
        self.calls += 1
        return float(self.megabytes.get(Path(folder).name, 0.0)), True


def rows(root: Path) -> list[dict]:
    log = root / ".trefoil" / "governor.jsonl"
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def test_measure_adds_up_files_without_following_links_and_stops_at_the_bound(tmp_path):
    for name, size in (("job/a.bin", 2048), ("job/cache/b.bin", 3072), ("outside/big.bin", 50000)):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(b"x" * size)
    try:
        (tmp_path / "job" / "link").symlink_to(tmp_path / "outside", target_is_directory=True)
    except (OSError, NotImplementedError):
        pass  # no symlinks here: the rest still holds
    assert diskwatch.measure(tmp_path / "job") == (5120 / MB, True)
    size, complete = diskwatch.measure(tmp_path / "job", entries=1)
    assert not complete and size < 5120 / MB
    assert diskwatch.measure(tmp_path / "missing") == (0.0, False)


def test_growth_uses_complete_sizes_of_the_current_run_inside_the_window(clock):
    now = clock()
    start = to_iso(now - timedelta(hours=3))
    history = [
        (now - timedelta(minutes=90), Sample(1, start, "work/a", 100.0)),  # outside the window
        (now - timedelta(minutes=40), Sample(1, start, "work/a", 1024.0)),
        (now - timedelta(minutes=20), Sample(1, start, "work/a", 99999.0, complete=False)),  # a partial walk
        (now - timedelta(minutes=10), Sample(1, start, "work/a", 4096.0, label="bake")),
        (now - timedelta(minutes=40), Sample(2, start, "work/b", 500.0)),
        (now - timedelta(minutes=10), Sample(2, start, "work/b", 400.0)),  # it shrank
        (now - timedelta(minutes=40), Sample(3, "an-earlier-run", "work/c", 10.0)),
        (now - timedelta(minutes=10), Sample(3, start, "work/c", 9000.0)),  # one size of this run only
        (now - timedelta(minutes=40), Sample(4, start, "work/d", 10.0)),
        (now - timedelta(minutes=10), Sample(4, start, "work/d", 522.0)),
    ]
    found = diskwatch.growth(history, {1: start, 2: start, 3: start, 4: start}, now, 60.0)
    assert [item.task for item in found] == [1, 4]
    assert found[0].grown_mb == 3072.0 and found[0].minutes == 30.0 and found[0].gb_per_hour == 6.0
    assert found[0].describe() == "task 1 (bake) grew 3.0 GB in 30 min (6.0 GB/h), now 4.0 GB in work/a"
    assert diskwatch.top_reason(found, limit=1) == ("largest disk growth among running tasks: " + found[0].describe())
    assert diskwatch.top_reason([]) == ""
    assert diskwatch.growth(history, {4: start}, now, 60.0)[0].task == 4  # a task that ended is left out


def test_drives_are_read_once_each_and_name_their_lanes():
    devices = {"/data/work": 1, "/data/work/t1": 1, "/gone": OSError(5, "Input/output error")}
    usage = {"/data/work": Usage(500 * 1024 * MB, 0, 8.5 * 1024 * MB), "/scratch": Usage(100 * 1024 * MB, 0, 40 * 1024 * MB)}

    def device(path):
        found = devices.get(Path(path).as_posix())
        if found is None:
            if Path(path).as_posix() == "/scratch":
                return 2
            raise FileNotFoundError(2, "No such file or directory")
        if isinstance(found, OSError):
            raise found
        return found

    def read(path):
        return usage[Path(path).as_posix()]

    found = diskwatch.drives([("/data/work", ""), ("/data/work/t1", "codex"), ("/scratch/t2/not-made-yet", "claude"),
                              ("/scratch/t2/not-made-yet", "codex"), ("/gone", "codex"), ("", "codex")], read, device)
    assert [drive.describe() for drive in found] == [
        "/data/work (lanes codex): 8.5 GB free of 500.0 GB",
        "/gone (lanes codex): free space not read (Input/output error)",
        "/scratch (lanes claude, codex): 40.0 GB free of 100.0 GB",
    ]


def test_disk_settings_are_validated_and_off_by_default(root):
    config = make_config(root, lanes={"codex": {}})
    assert not governor_settings_from_table({"groups": {"agents": "codex"}}, config).disk.enabled
    with pytest.raises(ConfigError) as excinfo:
        governor_settings_from_table({"disk_sample_minutes": -1, "disk_warn_gb_per_hour": "fast", "disk_scan_entries": 0}, config)
    text = str(excinfo.value)
    assert "disk_sample_minutes must be a number of 0 or more" in text
    assert "disk_warn_gb_per_hour must be a number of 0 or more" in text
    assert "disk_scan_entries must be a whole number of 1 or more" in text


def test_nothing_is_measured_unless_the_owner_turns_it_on(root, clock):
    pueue = FakePueue(clock)
    pueue.add(1, "Running", folder=folder(root, "bake"), started=clock() - timedelta(hours=1), root=root)
    gov = governor(root, clock, pueue)
    gov.measure_folder = lambda *args: pytest.fail("measured a folder with disk_sample_minutes = 0")
    result = gov.tick("run")
    assert result.disk_sizes == () and not [row for row in rows(root) if row.get("event") == "disk"]


def test_running_task_folders_are_sampled_and_a_disk_hold_names_the_top_growers(root, clock):
    pueue = FakePueue(clock, {"agents": 4})
    started = clock() - timedelta(hours=1)
    pueue.add(1, "Running", folder=folder(root, "bake"), label="bake", started=started, root=root)
    pueue.add(2, "Running", folder=folder(root, "notes"), started=started, root=root)
    pueue.add(3, "Running", started=started, root=root)  # no task folder: nothing to measure
    pueue.add(4, folder=folder(root, "next"), root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 4}}, thresholds={"disk_free_mb_min": 20000},
                   table={"disk_sample_minutes": 10}, readings=replace(reading(), disk_free_mb=8500.0))
    gov.measure_folder = sizes = Sizes(bake=1024, notes=1)
    first = gov.tick("run")
    assert [(sample.task, sample.folder, sample.mb) for sample in first.disk_sizes] == [(1, "work/bake", 1024.0),
                                                                                         (2, "work/notes", 1.0)]
    assert first.decision(4).reasons == ("free disk 8500 MB is below the 20000 MB minimum",)  # one size: no rate yet

    clock.advance(minutes=5)
    assert gov.tick("run").disk_sizes == () and sizes.calls == 2  # not every tick
    sizes.megabytes["bake"] = 4096
    clock.advance(minutes=5)
    second = gov.tick("run")
    assert [sample.mb for sample in second.disk_sizes] == [4096.0, 1.0]
    assert second.decision(4).reasons == (
        "free disk 8500 MB is below the 20000 MB minimum (largest disk growth among running tasks: "
        "task 1 (bake) grew 3.0 GB in 10 min (18.0 GB/h), now 4.0 GB in work/bake)",)
    logged = [row for row in rows(root) if row.get("event") == "disk"]
    assert len(logged) == 2 and logged[1]["tasks"][0] == {"task": 1, "start": to_iso(started), "folder": "work/bake",
                                                        "mb": 4096.0, "label": "bake", "lane": "codex"}


def test_a_fast_growing_folder_is_warned_about_once_per_episode_also_after_a_restart(root, clock):
    pueue = FakePueue(clock)
    pueue.add(1, "Running", folder=folder(root, "bake"), started=clock() - timedelta(hours=1), root=root)
    table = {"disk_sample_minutes": 10, "disk_warn_gb_per_hour": 5}
    sizes = Sizes(bake=1024)
    gov = governor(root, clock, pueue, table=table)
    gov.measure_folder = sizes
    assert gov.tick("run").disk_warnings == ()
    sizes.megabytes["bake"] = 3072
    clock.advance(minutes=10)
    warned = gov.tick("run").disk_warnings
    assert [item.describe() for item in warned] == ["task 1 grew 2.0 GB in 10 min (12.0 GB/h), now 3.0 GB in work/bake"]
    sizes.megabytes["bake"] = 5120
    clock.advance(minutes=10)
    assert gov.tick("run").disk_warnings == ()  # still over: the same episode

    restarted = governor(root, clock, pueue, table=table)  # it reads the sizes and the warning back from the log
    restarted.measure_folder = sizes
    sizes.megabytes["bake"] = 7168
    clock.advance(minutes=10)
    again = restarted.tick("run")
    assert again.disk_sizes and again.disk_warnings == ()
    assert len([row for row in rows(root) if row.get("event") == "disk_warn"]) == 1

    for _ in range(7):  # it stops growing: the rate over the last hour falls below the warning
        clock.advance(minutes=10)
        restarted.tick("run")
    sizes.megabytes["bake"] = 20480
    clock.advance(minutes=10)
    assert len(restarted.tick("run").disk_warnings) == 1  # a new episode
    assert governor(root, clock, pueue, table={"disk_sample_minutes": 10}).tick("run").disk_warnings == ()  # no threshold


def test_the_owner_report_lists_every_drive_and_the_fastest_growing_folders(root, clock):
    pueue = FakePueue(clock)
    started = clock() - timedelta(hours=1)
    pueue.add(1, "Running", folder=folder(root, "bake"), label="bake", started=started, root=root)
    gov = governor(root, clock, pueue, table={"disk_sample_minutes": 10, "disk_warn_gb_per_hour": 5})
    gov.measure_folder = sizes = Sizes(bake=1024)
    gov.tick("shadow")
    sizes.megabytes["bake"] = 3072
    clock.advance(minutes=10)
    gov.tick("shadow")
    drives = [diskwatch.Drive("C:/", 8.5 * 1024, 476 * 1024, ("codex",)), diskwatch.Drive("D:/", 300 * 1024, 931 * 1024, ("claude",))]
    built = compose_report(gov.config, rows(root), list(gov.tasks), clock(), settings=gov.settings, drives=drives)
    text = built.markdown
    assert "## Disk\n\n- C:/ (lanes codex): 8.5 GB free of 476.0 GB\n- D:/ (lanes claude): 300.0 GB free of 931.0 GB\n" in text
    assert ("- task 1 (bake) grew 2.0 GB in 10 min (12.0 GB/h), now 3.0 GB in work/bake (over the 5 GB/h warning)"
            in text)
    assert text.index("## Disk") < text.index("## Modes")
    assert built.data["disk"]["drives"][0]["free_mb"] == 8704.0
    assert built.data["disk"]["growers"][0] == Growth(1, "work/bake", 3072.0, 2048.0, 10.0, "bake", "codex").to_dict()
    plain = compose_report(gov.config, [], [], clock(), settings=gov.settings)
    assert "## Disk" not in plain.markdown and plain.data["disk"] == {"drives": [], "growers": []}


def test_the_report_command_reads_free_space_where_the_governed_tasks_live(root):
    from test_cli_gov import CONFIG, Cli

    (root / "trefoil.toml").write_text(CONFIG, encoding="utf-8")
    cli = Cli(root)
    cli.pueue.add(1, folder=folder(root, "bake"), root=root)
    code, out, _ = cli("report", "--no-deliver")
    assert code == 0
    section = out.split("## Disk\n\n", 1)[1].split("\n\n", 1)[0]
    assert section.count("\n") == 0 and "(lanes codex)" in section and "GB free of" in section  # one drive, read once
