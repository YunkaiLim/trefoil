import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from trefoil.config import ConfigError
from trefoil.locks import (
    DIR_OWNER_FILE,
    OWNER_CLOCK,
    PID_OWNER_ISO,
    LockSpec,
    LockState,
    lock_specs_from_table,
    parse_owner_clock,
    parse_pid_owner_iso,
    read_locks,
)

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
PLUS8 = timezone(timedelta(hours=8))


def alive(*pids):
    return lambda pid: pid in pids


def test_a_missing_lock_is_free(tmp_path):
    specs = [LockSpec("engine", tmp_path / "engine.lock", PID_OWNER_ISO), LockSpec("gpu", tmp_path / "gpu.lock", DIR_OWNER_FILE)]
    assert read_locks(specs, NOW) == {"engine": LockState(held=False), "gpu": LockState(held=False)}


def test_pid_owner_iso_lock_reads_owner_pid_and_time(tmp_path):
    (tmp_path / "engine.lock").write_text("4321|build-job 4321 nightly|2026-01-05T19:30:00", encoding="utf-8")
    state = read_locks([LockSpec("engine", tmp_path / "engine.lock", PID_OWNER_ISO)], NOW, alive(4321), PLUS8)["engine"]
    assert state == LockState(True, "build-job 4321 nightly", 4321, datetime(2026, 1, 5, 11, 30, tzinfo=timezone.utc), "")
    assert state.describe("engine") == "lock engine is held by 'build-job 4321 nightly' since 2026-01-05 11:30 UTC"


def test_a_lock_whose_pid_is_gone_is_still_held_but_looks_stale(tmp_path):
    (tmp_path / "engine.lock").write_text("4321|someone|2026-01-05T11:00:00+00:00", encoding="utf-8")
    state = read_locks([LockSpec("engine", tmp_path / "engine.lock", PID_OWNER_ISO)], NOW, alive())["engine"]
    assert state.held and state.stale_hint == "looks stale: pid 4321 is not running"
    assert "(looks stale: pid 4321 is not running)" in state.describe("engine")


def test_pid_owner_iso_parsing_keeps_pipes_in_the_owner_and_flags_bad_lines():
    assert parse_pid_owner_iso("12|a|b|2026-01-05T12:00:00Z") == LockState(True, "a|b", 12, NOW, "")
    assert parse_pid_owner_iso("x|owner|2026-01-05T12:00:00Z").stale_hint == "no readable pid"
    assert parse_pid_owner_iso("12|owner|soon").stale_hint == "no readable time"
    assert parse_pid_owner_iso("just text") == LockState(True, "just text", stale_hint="not in the pid|owner|time format")


def test_owner_clock_lock_takes_the_last_matching_time_of_day():
    # 12:00 UTC is 20:00 at +08:00
    assert parse_owner_clock("web-flow 18:08", NOW, PLUS8) == LockState(True, "web-flow", None, datetime(2026, 1, 5, 10, 8, tzinfo=timezone.utc))
    later = parse_owner_clock("web-flow 21:15", NOW, PLUS8)
    assert later.since == datetime(2026, 1, 4, 13, 15, tzinfo=timezone.utc)  # yesterday evening
    assert parse_owner_clock("18:08", NOW, PLUS8).owner == ""
    assert parse_owner_clock("no time here", NOW, PLUS8).stale_hint == "no time of day in the lock line"


def test_owner_clock_lock_file(tmp_path):
    (tmp_path / "browser.lock").write_text("web-flow 18:08", encoding="utf-8")
    spec = LockSpec("browser", tmp_path / "browser.lock", OWNER_CLOCK, stale_after_minutes=60)
    state = read_locks([spec], NOW, local_tz=PLUS8)["browser"]
    assert state.held and state.owner == "web-flow" and state.pid is None
    assert state.stale_hint == "looks stale: older than 60 min"


def test_directory_lock_reads_its_owner_file_and_age(tmp_path):
    lock = tmp_path / "gpu.lock"
    lock.mkdir()
    (lock / "owner").write_text("render-lane 2026-01-05\n", encoding="utf-8")
    ten_minutes_ago = (NOW - timedelta(minutes=10)).timestamp()
    os.utime(lock / "owner", (ten_minutes_ago, ten_minutes_ago))
    fresh = read_locks([LockSpec("gpu", lock, DIR_OWNER_FILE, stale_after_minutes=20)], NOW)["gpu"]
    assert fresh == LockState(True, "render-lane 2026-01-05", None, NOW - timedelta(minutes=10), "")
    stale = read_locks([LockSpec("gpu", lock, DIR_OWNER_FILE, stale_after_minutes=5)], NOW)["gpu"]
    assert stale.held and stale.stale_hint == "looks stale: older than 5 min"


def test_directory_lock_without_an_owner_file_is_held(tmp_path):
    (tmp_path / "slot1").mkdir()
    state = read_locks([LockSpec("slot1", tmp_path / "slot1", DIR_OWNER_FILE)], NOW)["slot1"]
    assert state.held and state.owner == "" and state.since is not None


def test_a_lock_of_the_wrong_kind_is_held_and_says_so(tmp_path):
    (tmp_path / "engine.lock").mkdir()
    (tmp_path / "gpu.lock").write_text("someone", encoding="utf-8")
    states = read_locks(
        [LockSpec("engine", tmp_path / "engine.lock", PID_OWNER_ISO), LockSpec("gpu", tmp_path / "gpu.lock", DIR_OWNER_FILE)], NOW
    )
    assert states["engine"].held and states["engine"].stale_hint == "expected a file, found a directory"
    assert states["gpu"].held and states["gpu"].owner == "someone"
    assert states["gpu"].stale_hint == "expected a directory, found a file"


def test_reading_locks_never_writes_or_removes_anything(tmp_path, monkeypatch):
    (tmp_path / "engine.lock").write_text("1|dead-owner|2020-01-01T00:00:00Z", encoding="utf-8")
    (tmp_path / "gpu.lock").mkdir()
    (tmp_path / "gpu.lock" / "owner").write_text("old", encoding="utf-8")
    (tmp_path / "browser.lock").write_text("someone 01:00", encoding="utf-8")
    old = (NOW - timedelta(days=3)).timestamp()
    for path in (tmp_path / "engine.lock", tmp_path / "gpu.lock" / "owner", tmp_path / "browser.lock"):
        os.utime(path, (old, old))

    def snapshot():
        return sorted((str(p.relative_to(tmp_path)), p.is_dir(), p.stat().st_mtime, p.read_bytes() if p.is_file() else b"")
                      for p in tmp_path.rglob("*"))

    def refuse(*args, **kwargs):
        raise AssertionError("a lock reader must never delete or write")

    for module, name in ((os, "remove"), (os, "unlink"), (os, "rmdir"), (shutil, "rmtree"), (os, "rename"), (os, "replace")):
        monkeypatch.setattr(module, name, refuse)
    monkeypatch.setattr(Path, "unlink", refuse)
    monkeypatch.setattr(Path, "rmdir", refuse)
    monkeypatch.setattr(Path, "write_text", refuse)
    monkeypatch.setattr(Path, "write_bytes", refuse)
    before = snapshot()
    specs = [
        LockSpec("engine", tmp_path / "engine.lock", PID_OWNER_ISO, stale_after_minutes=1),
        LockSpec("gpu", tmp_path / "gpu.lock", DIR_OWNER_FILE, stale_after_minutes=1),
        LockSpec("browser", tmp_path / "browser.lock", OWNER_CLOCK, stale_after_minutes=1),
    ]
    states = read_locks(specs, NOW, alive())
    assert all(state.held and state.stale_hint.startswith("looks stale") for state in states.values())
    assert snapshot() == before


def test_lock_specs_come_from_a_table_relative_to_the_root(tmp_path):
    specs = lock_specs_from_table(
        {"engine": {"path": "locks/engine.lock", "format": "pid|owner|iso"},
         "gpu": {"path": "shared/gpu.lock", "format": "dir-owner-file", "stale_after_minutes": 20, "owner_file": "holder"}},
        tmp_path,
    )
    assert specs == (
        LockSpec("engine", tmp_path / "locks/engine.lock", PID_OWNER_ISO),
        LockSpec("gpu", tmp_path / "shared/gpu.lock", DIR_OWNER_FILE, 20.0, "holder"),
    )


def test_lock_table_lists_every_problem(tmp_path):
    with pytest.raises(ConfigError) as caught:
        lock_specs_from_table(
            {"engine": {"format": "pid"}, "bad name": {"path": "x", "format": "owner HH:MM", "stale_after_minutes": -1, "colour": 1},
             "gpu": "gpu.lock"},
            tmp_path,
        )
    assert caught.value.problems == [
        "[resources.locks.engine] path is required",
        "[resources.locks.engine] format must be one of: pid|owner|iso, owner HH:MM, dir-owner-file (got 'pid')",
        "[resources.locks.bad name] unknown key 'colour'",
        "[resources.locks.bad name] lock name 'bad name' must be letters, digits, '.', '_' or '-'",
        "[resources.locks.bad name] stale_after_minutes must be a number of 0 or more",
        "[resources.locks.gpu] must be a table",
    ]
    with pytest.raises(ValueError, match="format must be one of"):
        LockSpec("engine", tmp_path, "json")


# -- review fixes: a malformed lock file never stops the reader ------------------------------


@pytest.mark.parametrize("line, hint", [
    ("1736073600000|tool|2026-01-05T11:00:00Z", "no readable pid"),  # epoch milliseconds in the pid field
    ("\u00b2|tool|2026-01-05T11:00:00Z", "no readable pid"),  # a digit to str.isdigit, not to int()
    ("123|tool|0001-01-01T00:00:00+08:00", "no readable time"),  # converting it to UTC overflows
])
def test_malformed_lock_lines_hold_with_a_hint_instead_of_raising(tmp_path, line, hint):
    (tmp_path / "engine.lock").write_text(line, encoding="utf-8")
    state = read_locks([LockSpec("engine", tmp_path / "engine.lock", PID_OWNER_ISO)], NOW, alive(123))["engine"]
    assert state.held and state.stale_hint == hint


def test_the_default_pid_check_survives_a_pid_the_process_table_cannot_look_up(tmp_path):
    from trefoil.locks import default_pid_alive

    assert default_pid_alive(2**31 + 5) is False  # OverflowError on Windows; never raised


def test_a_lock_that_cannot_be_read_at_all_is_held(tmp_path, monkeypatch):
    import trefoil.locks as locks

    def broken(*args, **kwargs):
        raise RuntimeError("unexpected shape")

    monkeypatch.setattr(locks, "read_lock", broken)
    state = read_locks([LockSpec("engine", tmp_path / "engine.lock", PID_OWNER_ISO)], NOW)["engine"]
    assert state.held and state.stale_hint == "cannot be read: RuntimeError: unexpected shape"
