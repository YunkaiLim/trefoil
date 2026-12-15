"""Memory danger alerts: psutil fakes only, nothing real is read, stopped or signalled."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from trefoil import danger
from trefoil.danger import DangerSettings, DangerWatch, LockRef, Memory, TaskRef
from trefoil.report import ReportError, ReportSettings

NOW = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)
GB = 1024


def fake_process(pid, ppid, name, rss_mb, cmdline):
    return SimpleNamespace(info={"pid": pid, "ppid": ppid, "name": name,
                                 "memory_info": SimpleNamespace(rss=int(rss_mb * 1024 * 1024)), "cmdline": cmdline})


class Gone:
    @property
    def info(self):
        raise ProcessLookupError("went away")


LINUX = [
    fake_process(1, 0, "systemd", 12, ["/sbin/init"]),
    fake_process(100, 1, "pueued", 30, ["pueued", "-d"]),
    fake_process(200, 100, "sh", 2, ["sh", "-c", "python agent.py --task-dir work/level-07"]),
    fake_process(201, 200, "python3", 400, ["python3", "agent.py", "--task-dir", "work/level-07"]),
    fake_process(202, 201, "engine", 36 * GB, ["/opt/engine/bin/engine", "-headless"]),
    fake_process(300, 1, "browser", 2 * GB, ["/usr/bin/browser"]),
    fake_process(400, 1, "tool", 900, ["tool", "--serve"]),
]
WINDOWS = [
    fake_process(4, 0, "System", 1, []),
    fake_process(5000, 4, "pueued.exe", 30, ["C:\\Tools\\pueued.exe"]),
    fake_process(5100, 5000, "powershell.exe", 80, ["powershell.exe", "-Command",
                                                    "python agent.py --task-dir work\\level-07"]),
    fake_process(5200, 5100, "Python.exe", 400, ["C:\\Python\\Python.exe", "agent.py", "--task-dir", "C:\\proj\\work\\level-07"]),
    fake_process(5300, 5200, "Engine-Win64.exe", 36 * GB, ["C:\\Engine\\Engine-Win64.exe", "-nullrhi"]),
    fake_process(6000, 4, "explorer.exe", 150, ["C:\\Windows\\explorer.exe"]),
]
TASKS = [TaskRef(7, "python agent.py --task-dir work/level-07", "work/level-07", "level-07"),
         TaskRef(8, "python agent.py --task-dir work/docs", "work/docs", "docs")]


def processes(table):
    return danger.read_processes(lambda attrs: iter([*table, Gone()]))


# -- settings and readings -------------------------------------------------------------


def test_danger_keys_live_in_the_report_table():
    settings = ReportSettings.from_table({"danger_ram_free_mb": 6000, "danger_commit_percent": 85, "danger_top": 3})
    assert settings.danger == DangerSettings(ram_free_mb=6000, commit_percent=85, top=3)
    assert settings.danger.enabled and not ReportSettings().danger.enabled
    with pytest.raises(ReportError) as error:
        ReportSettings.from_table({"danger_ram_free_mb": -1, "danger_commit_percent": 120, "danger_top": 0,
                                   "danger_cooldown_minutes": "soon"})
    assert error.value.problems == [
        "[report] danger_ram_free_mb must be a number of 0 or more",
        "[report] danger_cooldown_minutes must be a number of 0 or more",
        "[report] danger_commit_percent must be a percentage from 0 to 100",
        "[report] danger_top must be a whole number of 1 or more",
    ]


def test_each_danger_line_says_what_crossed():
    settings = DangerSettings(ram_free_mb=6000, commit_percent=80, vram_free_mb=2000)
    assert danger.crossed(settings, Memory(4500, 81.4, 1500)) == [
        "free RAM 4500 MB is below the danger line of 6000 MB",
        "commit charge 81% is at or above the danger line of 80%",
        "free VRAM 1500 MB is below the danger line of 2000 MB",
    ]
    assert danger.crossed(settings, Memory(9000, 50, None)) == []
    assert danger.crossed(DangerSettings(), Memory(10, 99, 0)) == []  # every line off


def test_processes_are_read_with_their_working_set_and_gone_ones_skipped():
    table = processes(LINUX)
    assert len(table) == len(LINUX)
    engine = next(process for process in table if process.pid == 202)
    assert (engine.name, round(engine.working_set_mb), engine.ppid) == ("engine", 36 * GB, 201)


def test_commit_charge_from_meminfo_or_psutil(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 32000000 kB\nCommitLimit:    20000000 kB\nCommitted_AS:   16000000 kB\n", encoding="ascii")
    assert danger.commit_percent(meminfo) == pytest.approx(80.0)
    fake = SimpleNamespace(virtual_memory=lambda: SimpleNamespace(total=32 * GB, available=4 * GB),
                           swap_memory=lambda: SimpleNamespace(total=8 * GB, used=4 * GB))
    assert danger.commit_percent(tmp_path / "missing", fake) == pytest.approx(80.0)  # (28 + 4) of (32 + 8)
    assert danger.commit_percent(tmp_path / "missing", SimpleNamespace()) is None


# -- owners ---------------------------------------------------------------------------


def test_owner_via_the_process_tree_on_linux():
    owned = danger.owners(processes(LINUX), TASKS, [])
    assert owned[200] == owned[201] == owned[202] == "task #7"
    assert 100 not in owned and 300 not in owned  # the daemon and an outside process


def test_owner_via_the_process_tree_with_windows_naming():
    owned = danger.owners(processes(WINDOWS), TASKS, [])
    assert owned[5100] == owned[5200] == owned[5300] == "task #7"
    assert 6000 not in owned and 5000 not in owned


def test_owner_via_a_lock_files_pid():
    table = processes(LINUX)
    locks = [LockRef("engine", 400, owner="level-07 build"), LockRef("browser", 300, owner="someone else")]
    owned = danger.owners(table, [TaskRef(7, "unrelated command", "", "level-07")], locks)
    assert owned[400] == "task #7 (via lock engine)"
    assert owned[300] == "lock browser"
    assert 202 not in owned  # no task matched its command line


def test_a_folder_name_is_not_matched_inside_a_longer_name():
    table = processes([fake_process(10, 1, "agent", 100, ["agent", "--task-dir", "work/level-07b"])])
    assert danger.owners(table, TASKS, []) == {}


# -- the alert ------------------------------------------------------------------------


def test_the_alert_lists_the_largest_processes_and_their_owners():
    table = processes(LINUX)
    alert = danger.build_alert(NOW, ["free RAM 4500 MB is below the danger line of 6000 MB"], table,
                               danger.owners(table, TASKS, []), held_for_hardware=3, top=3)
    assert [(process.pid, owner) for process, owner in alert.top] == [(202, "task #7"), (300, ""), (400, "")]
    assert "| 202 | engine | 36,864 MB | task #7 |" in alert.markdown
    assert "| 300 | browser | 2,048 MB | unknown |" in alert.markdown
    assert "Trefoil is holding new releases while the hardware limits are crossed (3 task(s)" in alert.markdown
    assert "It does not stop, pause or signal any process" in alert.markdown
    assert "Check task #7" in alert.markdown and "unknown owner is outside the queue" in alert.markdown
    assert alert.to_dict()["top"][0] == {"pid": 202, "name": "engine", "working_set_mb": 36 * GB, "owner": "task #7"}


def test_the_alert_fires_once_and_cools_down(tmp_path):
    state = tmp_path / "danger_state.json"
    watch = DangerWatch(DangerSettings(ram_free_mb=6000, cooldown_minutes=30), state)
    reads = []

    def table():
        reads.append(1)
        return processes(LINUX)

    low, fine = Memory(4500), Memory(20000)
    assert watch.check(fine, NOW, table, TASKS, []) is None and reads == []  # nothing read when not in danger
    first = watch.check(low, NOW, table, TASKS, [])
    assert first is not None and first.crossed == ("free RAM 4500 MB is below the danger line of 6000 MB",)
    assert watch.check(low, NOW + timedelta(minutes=1), table, TASKS, []) is None
    assert watch.check(fine, NOW + timedelta(minutes=5), table, TASKS, []) is None
    assert watch.check(low, NOW + timedelta(minutes=6), table, TASKS, []) is None  # crossed again inside the cool-down
    assert len(reads) == 1
    restarted = DangerWatch(DangerSettings(ram_free_mb=6000, cooldown_minutes=30), state)
    assert restarted.check(low, NOW + timedelta(minutes=20), table, TASKS, []) is None
    assert restarted.check(low, NOW + timedelta(minutes=30), table, TASKS, []) is not None
    assert json.loads(state.read_text(encoding="utf-8"))["last_alert"].startswith("2026-01-05T10:30")


def test_the_alert_path_sits_next_to_the_reports():
    assert danger.alert_path(Path("reports"), NOW) == Path("reports") / "alert-20260105T100000Z.md"
