"""The gpu-heavy slot counted by use: a declared lock file that is absent frees the unit."""

import os
import stat
from datetime import timedelta
from pathlib import Path

import pytest

from trefoil import gpuslot
from trefoil.config import ConfigError

from conftest import make_config
from test_governor import FakePueue, folder, governor

SLOT = ["slot:gpu-heavy"]


def card(lock: str) -> str:
    return f"---\ngpu_lock: {lock}\n---\nBuild the scene.\n"


def test_the_card_names_the_lock_file_before_the_lane_and_relative_paths_start_at_the_working_directory(tmp_path):
    assert gpuslot.lock_file({}, "", "", tmp_path) == (None, "")
    assert gpuslot.lock_file({"gpu_lock": "engine.lock"}, "lane.lock", str(tmp_path / "wd"), tmp_path) == (
        tmp_path / "wd" / "engine.lock", "the card")
    assert gpuslot.lock_file({}, "lane.lock", "", tmp_path) == (tmp_path / "lane.lock", "the lane")
    absolute = (tmp_path / "shared" / "engine.lock").as_posix()
    assert gpuslot.lock_file({}, absolute, str(tmp_path / "wd"), tmp_path)[0] == Path(absolute)
    assert gpuslot.lock_file({"gpu_lock": 7}, "lane.lock", "", tmp_path) == (None, "gpu_lock on the card is not a path")


def test_only_a_clearly_absent_file_counts_as_unused(tmp_path):
    lock = tmp_path / "engine.lock"
    assert gpuslot.unused(lock) == (True, "")
    lock.write_text("held", encoding="utf-8")
    assert gpuslot.unused(lock) == (False, "")
    unused, why = gpuslot.unused(tmp_path / "never-made" / "engine.lock")
    assert not unused and "does not exist" in why  # a wrong path must not free the slot for good

    def denied(path):
        raise PermissionError(13, "Permission denied")

    unused, why = gpuslot.unused(lock, denied)
    assert not unused and "cannot be checked (Permission denied)" in why

    def parent_is_a_file(path):
        if Path(path) == lock:
            raise FileNotFoundError(2, "No such file")
        return os.stat_result((stat.S_IFREG, 0, 0, 0, 0, 0, 0, 0, 0, 0))

    unused, why = gpuslot.unused(lock, parent_is_a_file)
    assert not unused and "is not a folder" in why


def test_a_lane_gpu_lock_must_be_a_path(root):
    with pytest.raises(ConfigError) as excinfo:
        make_config(root, lanes={"codex": {"gpu_lock": 3}})
    assert "[lanes.codex] gpu_lock must be a path" in str(excinfo.value)
    assert make_config(root, lanes={"codex": {"gpu_lock": " engine.lock "}}).lane("codex").gpu_lock == "engine.lock"


def test_without_a_declared_lock_file_a_running_task_holds_the_slot_as_before(root, clock):
    pueue = FakePueue(clock, {"agents": 3})
    pueue.add(1, "Running", folder=folder(root, "r1", SLOT), started=clock() - timedelta(hours=1), root=root)
    pueue.add(2, folder=folder(root, "next", SLOT), root=root)
    result = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 3}}).tick("shadow")
    assert result.decision(2).reasons == ("slot gpu-heavy is full (1 of 1 in use)",)
    assert result.notes == ()


def test_the_slot_is_free_while_the_lock_file_is_absent_and_taken_again_when_it_reappears(root, clock):
    pueue = FakePueue(clock, {"agents": 3})
    pueue.add(1, "Running", folder=folder(root, "r1", SLOT, brief=card("work/r1/engine.lock")),
              started=clock() - timedelta(hours=1), root=root)
    pueue.add(2, folder=folder(root, "next", SLOT), root=root)
    lock = root / "work" / "r1" / "engine.lock"
    lock.write_text("held", encoding="utf-8")
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 3}})
    assert gov.tick("shadow").decision(2).reasons == ("slot gpu-heavy is full (1 of 1 in use)",)

    lock.unlink()  # the engine is closed: the task goes on with CPU work
    clock.advance(minutes=1)
    freed = gov.tick("shadow")
    assert freed.released == (2,)
    assert freed.notes == ("task 1 is not counted in the gpu-heavy slot: its gpu_lock file work/r1/engine.lock "
                           "(from the card) is absent",)
    clock.advance(minutes=1)
    assert gov.tick("shadow").notes == ()  # said once, not on every tick

    lock.write_text("held", encoding="utf-8")  # the engine is open again
    clock.advance(minutes=1)
    again = gov.tick("shadow")
    assert again.decision(2).reasons == ("slot gpu-heavy is full (1 of 1 in use)",)


def test_a_lane_lock_file_applies_to_every_task_of_the_lane(root, clock):
    pueue = FakePueue(clock, {"agents": 3})
    pueue.add(1, "Running", folder=folder(root, "r1", SLOT), started=clock() - timedelta(hours=1), root=root)
    pueue.add(2, folder=folder(root, "next", SLOT), root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 3, "gpu_lock": "engine.lock"}})
    result = gov.tick("shadow")
    assert result.released == (2,)
    assert "engine.lock (from the lane) is absent" in result.notes[0]


def test_a_task_that_just_started_keeps_the_slot_until_it_is_warm(root, clock):
    pueue = FakePueue(clock, {"agents": 3})
    pueue.add(1, "Running", folder=folder(root, "r1", SLOT, brief=card("work/r1/engine.lock")),
              started=clock() - timedelta(seconds=5), root=root)
    pueue.add(2, folder=folder(root, "next", SLOT), root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 3}}, table={"warmup_seconds": 60})
    assert gov.tick("shadow").decision(2).reasons == ("slot gpu-heavy is full (1 of 1 in use)",)  # no lock file yet
    clock.advance(minutes=2)
    assert gov.tick("shadow").released == (2,)


def test_an_unsure_check_keeps_the_slot_and_says_why(root, clock):
    pueue = FakePueue(clock, {"agents": 3})
    pueue.add(1, "Running", folder=folder(root, "r1", SLOT, brief=card("gone/engine.lock")),
              started=clock() - timedelta(hours=1), root=root)
    pueue.add(2, "Running", folder=folder(root, "r2", SLOT, brief="---\ngpu_lock: 7\n---\nBuild.\n"),
              started=clock() - timedelta(hours=1), root=root)
    pueue.add(3, folder=folder(root, "next", SLOT), root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 3}})
    result = gov.tick("shadow")
    assert result.decision(3).reasons == ("slot gpu-heavy is full (2 of 1 in use)",)
    assert len(result.notes) == 2
    assert result.notes[0].startswith("task 1 keeps its gpu-heavy slot: the folder of ") and "does not exist" in result.notes[0]
    assert result.notes[1] == "task 2 keeps its gpu-heavy slot: gpu_lock on the card is not a path"


def test_other_slots_locks_and_memory_limits_still_hold_while_the_gpu_slot_is_free(root, clock):
    pueue = FakePueue(clock, {"agents": 3})
    pueue.add(1, "Running", folder=folder(root, "r1", ["slot:gpu-heavy", "slot:engine"], brief=card("work/r1/engine.lock")),
              started=clock() - timedelta(hours=1), root=root)
    pueue.add(2, folder=folder(root, "next", ["slot:gpu-heavy", "slot:engine"]), root=root)
    pueue.add(3, folder=folder(root, "big", ["slot:gpu-heavy", "vram_mb:4000"]), root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 3}}, thresholds={"gpu_vram_used_mb_max": 3000})
    result = gov.tick("shadow")
    assert result.decision(2).reasons == ("slot engine is full (1 of 1 in use)",)
    assert "push used VRAM to 5000 MB" in " ".join(result.decision(3).reasons)  # the reading still limits GPU work
