"""Governor mode against a fake pueue: nothing real is started, paused or killed."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from trefoil.config import ConfigError
from trefoil.executors import PueueClient
from trefoil.executors.pueue import ExternalTask
from trefoil.governor import (
    HOLD,
    RELEASE,
    SKIP,
    Governor,
    GovernorSettings,
    InferRule,
    governor_settings_from_table,
    load_governor_settings,
    profile,
    queue_holds,
)
from trefoil.hardware import GpuReading, HardwareReading
from trefoil.hardware.fake import FakeBackend
from trefoil.locks import PID_OWNER_ISO, LockSpec

from conftest import make_config


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone(timedelta(hours=8))).isoformat()


class FakePueue:
    """Stands in for the pueue binary behind ``PueueClient``.

    It answers ``status --json`` from its own task table, applies release commands to
    that table, and ``schedule()`` plays pueue's scheduler (queued tasks start while
    their group has room). It never runs anything."""

    def __init__(self, clock, groups=None):
        self.clock = clock
        self.tasks: dict[int, dict] = {}
        self.groups = {name: {"status": "Running", "parallel_tasks": n} for name, n in (groups or {"agents": 2}).items()}
        self.calls: list[list[str]] = []
        self.failing: set[str] = set()

    def add(self, task_id, status="Stashed", group="agents", folder=None, label=None, deps=(), priority=0,
            started=None, result=None, enqueue_at=None, root=Path(".")):
        command = f"python agent.py --task-dir work/{folder}" if folder else "python tool.py --plain"
        self.tasks[task_id] = {
            "id": task_id, "group": group, "status": status, "label": label, "dependencies": list(deps),
            "priority": priority, "command": command, "path": str(root), "started": started, "result": result,
            "enqueue_at": enqueue_at,
        }
        return task_id

    def set(self, task_id, **changes):
        self.tasks[task_id].update(changes)

    def running(self, group=None):
        return [t for t in self.tasks.values() if t["status"] == "Running" and group in (None, t["group"])]

    def schedule(self):
        for task in sorted(self.tasks.values(), key=lambda t: (-t["priority"], t["id"])):
            group = self.groups[task["group"]]
            limit = group["parallel_tasks"] or 10**6
            if task["status"] == "Queued" and group["status"] == "Running" and len(self.running(task["group"])) < limit:
                task.update(status="Running", started=self.clock())

    def status_json(self) -> str:
        now = self.clock()
        tasks = {}
        for task in self.tasks.values():
            status = task["status"]
            if status == "Stashed":
                value = {"Stashed": {"enqueue_at": iso(task["enqueue_at"]) if task["enqueue_at"] else None}}
            elif status == "Queued":
                value = {"Queued": {"enqueued_at": iso(now)}}
            elif status in ("Running", "Paused"):
                value = {status: {"enqueued_at": iso(now), "start": iso(task["started"] or now)}}
            else:
                start = task["started"] or now - timedelta(minutes=30)
                value = {"Done": {"enqueued_at": iso(start), "start": iso(start), "end": iso(now - timedelta(minutes=1)),
                                  "result": task["result"] or "Success"}}
            tasks[str(task["id"])] = {
                "id": task["id"], "created_at": iso(now - timedelta(hours=1)), "original_command": task["command"],
                "command": task["command"], "path": task["path"], "envs": {"FAKE_SECRET": "synthetic"},
                "group": task["group"], "dependencies": task["dependencies"], "priority": task["priority"],
                "label": task["label"], "status": value,
            }
        return json.dumps({"tasks": tasks, "groups": self.groups})

    def __call__(self, argv, **kwargs):
        args = list(argv[1:])
        self.calls.append(args)
        if args == ["status", "--json"]:
            return SimpleNamespace(returncode=0, stdout=self.status_json(), stderr="")
        verb = args[0]
        if verb in self.failing:
            return SimpleNamespace(returncode=1, stdout="", stderr=f"Error: {verb} refused")
        if verb in ("enqueue", "stash", "start"):
            task = self.tasks[int(args[1])]
            if verb == "enqueue":
                task["status"] = "Queued"
            elif verb == "stash":
                task["status"] = "Stashed"
            else:
                task.update(status="Running", started=task["started"] if task["status"] == "Paused" else self.clock())
        elif verb == "parallel":
            self.groups[args[2]]["parallel_tasks"] = int(args[3])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    @property
    def release_calls(self):
        return [call for call in self.calls if call[0] != "status"]


class NoReleaseClient:
    """A client whose every write raises: proves shadow mode never calls one."""

    def __init__(self, pueue):
        self._client = PueueClient(run=pueue)

    def status(self):
        return self._client.status()

    def groups(self):
        return self._client.groups()

    def _refuse(self, *args, **kwargs):
        raise AssertionError("shadow mode must not call a release method")

    enqueue = start = stash = set_parallel = add_stashed = _refuse


def folder(root: Path, name: str, resources=None, effort=None, brief=None) -> str:
    path = root / "work" / name
    path.mkdir(parents=True, exist_ok=True)
    if resources is not None:
        (path / "RESOURCES.txt").write_text("\n".join(resources) + "\n", encoding="utf-8")
    if effort is not None:
        (path / "EFFORT.txt").write_text(effort + "\n", encoding="utf-8")
    if brief is not None:
        (path / "TASK.md").write_text(brief, encoding="utf-8")
    return name


def reading(cpu=5.0, ram_used=4000.0, vram_used=1000.0):
    gpu = GpuReading(0, "Fake GPU", vram_used, 16000.0, temperature_c=40.0, power_w=30.0)
    return HardwareReading(cpu, ram_used, 32000.0, gpus=(gpu,))


def governor(root, clock, pueue, groups=None, lanes=None, thresholds=None, table=None, readings=None, client=None, **kwargs):
    tables = {"lanes": lanes if lanes is not None else {"codex": {"max_parallel": 2}}}
    if thresholds:
        tables["hardware"] = {"thresholds": thresholds}
    config = make_config(root, **tables)
    settings = governor_settings_from_table({"groups": groups or {"agents": "codex"}, **(table or {})}, config)
    backend = FakeBackend(readings if readings is not None else reading())
    return Governor(config, client or PueueClient(run=pueue), backend, clock, settings=settings, **kwargs)


@pytest.fixture
def pueue(clock):
    return FakePueue(clock)


# -- lane caps ------------------------------------------------------------------------


def test_a_tick_reads_pueue_status_once(root, clock, pueue):
    """Audit 2, medium: the tick asked for the tasks and the groups with two `status --json` calls."""
    pueue.add(1, root=root)
    pueue.add(2, "Running", started=clock() - timedelta(minutes=5), root=root)
    gov = governor(root, clock, pueue)
    for mode in ("shadow", "run"):
        before = len([call for call in pueue.calls if call[0] == "status"])
        gov.tick(mode)
        assert len([call for call in pueue.calls if call[0] == "status"]) - before == 1, mode


def test_a_client_without_read_is_asked_for_tasks_and_groups(root, clock, pueue):
    class Plain:  # only the QueueClient protocol, as a test's own fake may have
        def __init__(self, inner):
            self.inner = inner

        def status(self):
            return self.inner.status()

        def groups(self):
            return self.inner.groups()

    pueue.add(1, root=root)
    gov = governor(root, clock, pueue, client=Plain(PueueClient(run=pueue)))
    assert gov.tick("shadow").decision(1).action == RELEASE


def test_an_unchanged_hold_is_logged_once_although_its_vram_number_moves(root, clock, pueue):
    """Issue 49: a live number in a reason (used VRAM) is not part of the dedup key; a reason
    that starts or stops holding is."""
    from itertools import cycle

    from trefoil.wiring import read_decision_log

    pueue.add(1, folder=folder(root, "gpu", resources=["vram_mb:2000"]), root=root)
    used = cycle([10708.0, 10716.0, 10701.0, 10730.0])
    gov = governor(root, clock, pueue, thresholds={"gpu_vram_used_mb_max": 6000},
                   readings=lambda: reading(vram_used=next(used)))

    def logged():
        return [row for row in read_decision_log(gov.log_path) if row.get("task") == 1]

    results = []
    for _ in range(4):
        results.append(gov.tick("shadow"))
        clock.advance(seconds=30)
    assert len({result.decision(1).reasons for result in results}) == 4  # the text moved every tick ...
    (row,) = logged()  # ... and the hold was logged once, with the numbers of the tick that logged it
    assert row["decision"] == HOLD and any("10708 MB" in reason for reason in row["reasons"])
    assert len([row for row in read_decision_log(gov.log_path) if row.get("event") == "tick"]) == 3  # heartbeats

    pueue.groups["agents"]["status"] = "Paused"  # a check starts holding: logged again
    gov.tick("shadow")
    clock.advance(seconds=30)
    gov.tick("shadow")  # unchanged again
    clock.advance(seconds=30)
    pueue.groups["agents"]["status"] = "Running"  # ... and stops: logged again
    gov.tick("shadow")
    rows = logged()
    assert len(rows) == 3 and "group agents is paused" in rows[1]["reasons"] and "group agents is paused" not in rows[2]["reasons"]


def test_reason_templates_mask_live_values_and_keep_ids():
    from trefoil.governor import reason_template

    assert reason_template("GPU 0 VRAM used 10708 MB is over the 6000 MB maximum") == (
        reason_template("GPU 0 VRAM used 10716 MB is over the 6000 MB maximum"))
    assert reason_template("GPU 0 VRAM used 10708 MB is over the 6000 MB maximum") != (
        reason_template("GPU 1 VRAM used 10708 MB is over the 6000 MB maximum"))
    assert reason_template("group agents runs 1 of its 2 parallel tasks") == (
        reason_template("group agents runs 2 of its 2 parallel tasks"))
    assert reason_template("average CPU 91% is over the 90% maximum") == reason_template("average CPU 97% is over the 90% maximum")
    assert reason_template("waits for task 12 (Running)") != reason_template("waits for task 13 (Running)")
    assert reason_template("lane codex max_parallel 2 reached") == "lane codex max_parallel 2 reached"
    assert reason_template("starting it would leave -500 MB of free RAM (minimum 8192 MB) (including 2 warming tasks)") == (
        "starting it would leave #MB of free RAM (minimum #MB) (including # warming tasks)")


def test_never_releases_beyond_the_lane_cap(root, clock, pueue):
    pueue.groups["agents"]["parallel_tasks"] = 8  # an owner script reset it high
    pueue.add(1, "Running", started=clock() - timedelta(minutes=5), root=root)
    for task_id in range(2, 7):
        pueue.add(task_id, root=root)
    gov = governor(root, clock, pueue)
    first = gov.tick("run")
    assert first.actions_taken == ("parallel agents 2", "enqueue 2")
    assert [d.action for d in first.decisions] == [RELEASE, HOLD, HOLD, HOLD, HOLD]
    assert first.decision(3).reasons == ("group agents runs 2 of its 2 parallel tasks", "lane codex max_parallel 2 reached",
                                         "lane codex already released task 2 in this pass")
    peak = 0
    for _ in range(6):
        pueue.schedule()
        peak = max(peak, len(pueue.running()))
        result = gov.tick("run")
        assert result.released == ()
        assert all("lane codex max_parallel 2 reached" in d.reasons for d in result.decisions)
        clock.advance(seconds=30)
    assert peak == 2 and len(pueue.running()) == 2
    assert [call for call in pueue.release_calls if call[0] == "parallel"] == [["parallel", "--group", "agents", "2"]]

    pueue.set(1, status="Done", result="Success")
    assert gov.tick("run").released == (3,)


def test_one_release_per_lane_per_tick_in_priority_then_id_order(root, clock, pueue):
    pueue.groups["writers"] = {"status": "Running", "parallel_tasks": 3}
    pueue.add(3, root=root)
    pueue.add(4, priority=5, root=root)
    pueue.add(5, root=root)
    pueue.add(6, group="writers", root=root)
    gov = governor(root, clock, pueue, groups={"agents": "codex", "writers": "claude"},
                   lanes={"codex": {"max_parallel": 3}, "claude": {"max_parallel": 1}})
    result = gov.tick("run")
    assert result.released == (4, 6)
    assert result.decision(3).reasons == ("lane codex already released task 4 in this pass",)
    assert ["enqueue", "4"] in pueue.release_calls and ["enqueue", "6"] in pueue.release_calls
    assert gov.tick("run").released == (3,)  # 4 is still starting and counts against the cap


# -- hardware ---------------------------------------------------------------------------


def test_low_free_ram_holds_every_task(root, clock, pueue):
    pueue.add(1, folder=folder(root, "text"), root=root)
    pueue.add(2, folder=folder(root, "render", ["vram_mb:4000"]), group="gpu", root=root)
    pueue.groups["gpu"] = {"status": "Running", "parallel_tasks": 1}
    gov = governor(root, clock, pueue, groups={"agents": "codex", "gpu": "claude"},
                   thresholds={"ram_free_mb_min": 8000}, readings=reading(ram_used=26000))
    result = gov.tick("shadow")
    assert [d.action for d in result.decisions] == [HOLD, HOLD]
    assert all("free RAM 6000 MB is below the 8000 MB minimum" in d.reasons for d in result.decisions)


def test_high_used_vram_holds_gpu_tasks_only(root, clock, pueue):
    pueue.groups["gpu"] = {"status": "Running", "parallel_tasks": 1}
    pueue.add(1, folder=folder(root, "text"), root=root)
    pueue.add(2, folder=folder(root, "render", ["vram_mb:4000", "slot:gpu-heavy"]), group="gpu", root=root)
    gov = governor(root, clock, pueue, groups={"agents": "codex", "gpu": "claude"},
                   thresholds={"gpu_vram_used_mb_max": 6000, "gpu_vram_percent": 0}, readings=reading(vram_used=9000))
    result = gov.tick("shadow")
    assert result.decision(1).action == RELEASE
    assert result.decision(2).action == HOLD
    assert result.decision(2).reasons == (
        "GPU 0 VRAM used 9000 MB is over the 6000 MB maximum",
        "starting it would push used VRAM to 13000 MB on the least-loaded GPU (maximum 6000 MB)",
    )


def test_cpu_is_averaged_so_a_spike_does_not_hold_but_a_sustained_load_does(root, clock, pueue):
    pueue.add(1, root=root)
    samples = [reading(cpu=value) for value in (30, 30, 100, 95, 95)]
    gov = governor(root, clock, pueue, thresholds={"cpu_percent": 0, "cpu_avg_percent_max": 80}, readings=samples)
    actions = [gov.tick("shadow").decision(1) for _ in samples]
    assert [d.action for d in actions] == [RELEASE, RELEASE, RELEASE, RELEASE, HOLD]  # averages 30, 30, 53, 75, 97
    assert actions[-1].reasons == ("average CPU 97% is over the 80% maximum",)


def test_a_task_that_started_moments_ago_counts_its_memory_until_warm(root, clock, pueue):
    pueue.add(1, "Running", folder=folder(root, "big", ["ram_mb:8000"]), started=clock() - timedelta(seconds=10), root=root)
    pueue.add(2, folder=folder(root, "small", ["ram_mb:2000"]), root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 3}},
                   thresholds={"ram_free_mb_min": 8000, "ram_percent": 0}, readings=reading(ram_used=15000))
    held = gov.tick("shadow").decision(2)
    assert held.action == HOLD
    assert held.reasons == ("starting it would leave 7000 MB of free RAM (minimum 8000 MB) (including 1 warming task)",)
    clock.advance(minutes=2)  # past warmup_seconds: the reading now shows the load
    assert gov.tick("shadow").decision(2).action == RELEASE


def test_no_hardware_reading_holds_everything(root, clock, pueue):
    pueue.add(1, root=root)

    def broken():
        raise RuntimeError("sensor offline")

    gov = governor(root, clock, pueue, readings=broken)
    result = gov.tick("run")
    assert result.decision(1).action == HOLD
    assert result.decision(1).reasons == ("no hardware reading; nothing is released without one",)
    assert result.errors == ("cannot read the hardware: sensor offline",)


def _reading_rows(root):
    log = root / ".trefoil" / "governor.jsonl"
    return [row for row in map(json.loads, log.read_text(encoding="utf-8").splitlines()) if row.get("event") == "reading"]


def test_each_tick_logs_the_reading_it_used_only_when_it_moved_by_a_step(root, clock, pueue):
    pueue.add(1, root=root)
    samples = [reading(ram_used=4000), reading(ram_used=4100), reading(ram_used=4100, vram_used=1200),
               reading(ram_used=6000), reading(ram_used=6000, cpu=40.0)]
    gov = governor(root, clock, pueue, readings=samples)
    for _ in samples:
        gov.tick("shadow")
        clock.advance(seconds=30)
    rows = _reading_rows(root)
    assert rows[0] == {"at": "2026-01-05T12:00:00.000+00:00", "mode": "shadow", "event": "reading",
                       "ram_free_mb": 28000, "ram_total_mb": 32000, "cpu_percent": 5.0, "cpu_avg_percent": 5.0,
                       "gpus": [{"index": 0, "vram_used_mb": 1000, "vram_total_mb": 16000}]}
    # 100 MB of RAM and 200 MB of VRAM are under the step: no row; 1900 MB of RAM and a CPU jump are over it
    assert [row["ram_free_mb"] for row in rows] == [28000, 26000, 26000]
    assert rows[2]["cpu_percent"] == 40.0


def test_a_failed_reading_is_logged_with_the_probe_error_once(root, clock, pueue):
    pueue.add(1, root=root)

    def broken():
        raise RuntimeError("sensor offline")

    gov = governor(root, clock, pueue, readings=broken)
    gov.tick("run")
    gov.tick("run")
    assert [{k: v for k, v in row.items() if k != "at"} for row in _reading_rows(root)] == [
        {"mode": "run", "event": "reading", "missing": True, "probe_errors": ["cannot read the hardware: sensor offline"]}]


def test_a_gpu_probe_note_is_kept_in_the_reading_row(root, clock, pueue):
    pueue.add(1, root=root)
    blind = HardwareReading(5.0, 4000.0, 32000.0, gpus=(), gpu_note="the GPU tool did not answer within 10 s")
    governor(root, clock, pueue, readings=blind).tick("shadow")
    (row,) = _reading_rows(root)
    assert row["gpus"] == [] and row["probe_errors"] == ["the GPU tool did not answer within 10 s"]


# -- resources and locks --------------------------------------------------------------


def test_engine_browser_and_text_tasks_run_together_while_resources_are_disjoint(root, clock):
    pueue = FakePueue(clock, {"engine": 2, "web": 2, "text": 4})
    pueue.add(1, group="engine", folder=folder(root, "e1", ["slot:engine", "lock:engine"]), root=root)
    pueue.add(2, group="engine", folder=folder(root, "e2", ["slot:engine"]), root=root)
    pueue.add(3, group="web", folder=folder(root, "b1", ["slot:browser"]), root=root)
    pueue.add(4, group="text", folder=folder(root, "t1"), root=root)
    pueue.add(5, group="text", folder=folder(root, "t2"), root=root)
    gov = governor(root, clock, pueue, groups={"engine": "codex", "web": "claude", "text": "gemini"},
                   lanes={"codex": {"max_parallel": 2}, "claude": {"max_parallel": 2}, "gemini": {"max_parallel": 4}})
    first = gov.tick("run")
    assert first.released == (1, 3, 4)
    assert first.decision(2).reasons == ("lane codex already released task 1 in this pass", "slot engine is full (1 of 1 in use)")
    pueue.schedule()
    assert {t["id"] for t in pueue.running()} == {1, 3, 4}
    second = gov.tick("run")
    assert second.released == (5,)
    assert second.decision(2).reasons == ("slot engine is full (1 of 1 in use)",)


def test_a_lock_held_by_another_process_holds_the_task(root, clock, pueue):
    lock = root / "locks" / "engine.lock"
    lock.parent.mkdir()
    lock.write_text("777|outside-tool|2026-01-05T11:00:00Z", encoding="utf-8")
    spec = LockSpec("engine", lock, PID_OWNER_ISO)
    pueue.add(1, folder=folder(root, "e1", ["lock:engine"]), root=root)
    gov = governor(root, clock, pueue, lock_specs=[spec], pid_alive=lambda pid: True)
    result = gov.tick("run")
    assert result.decision(1).action == HOLD
    assert result.decision(1).reasons == ("lock engine is held by 'outside-tool' since 2026-01-05 11:00 UTC",)
    assert lock.read_text(encoding="utf-8") == "777|outside-tool|2026-01-05T11:00:00Z"  # never touched
    lock.unlink()  # the owner of the lock releases it
    assert gov.tick("run").released == (1,)


def test_a_task_paused_on_the_governors_behalf_is_resumed_even_while_it_holds_its_own_lock(root, clock, pueue):
    lock = root / "engine.lock"
    lock.write_text("4321|nightly 4321|2026-01-05T11:00:00Z", encoding="utf-8")
    pueue.add(1, "Paused", label="nightly", folder=folder(root, "n1", ["slot:engine", "lock:engine", "ram_mb:30000"]),
              started=clock() - timedelta(hours=1), root=root)
    pueue.add(2, "Paused", label="someone-else", started=clock() - timedelta(hours=1), root=root)
    gov = governor(root, clock, pueue, lock_specs=[LockSpec("engine", lock, PID_OWNER_ISO)], pid_alive=lambda pid: True,
                   paused_by_governor=[1])
    result = gov.tick("run")
    assert result.decision(1).action == RELEASE and result.decision(1).via == "start"
    assert result.decision(2) is None  # paused by someone else: not a candidate, only named in a note
    assert ("paused tasks left alone and not counted against any group or lane limit: 2 (paused outside the governor; "
            "not in [governor] paused_by_governor)") in result.notes
    assert pueue.release_calls == [["start", "1"]]


def test_a_task_paused_outside_the_governor_is_left_alone_and_not_counted(root, clock, pueue):
    pueue.add(1, "Paused", folder=folder(root, "p1", ["slot:engine"]), started=clock() - timedelta(hours=1), root=root)
    pueue.add(2, folder=folder(root, "e2", ["slot:engine"]), root=root)
    pueue.add(3, folder=folder(root, "t3"), root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 3}})
    result = gov.tick("shadow")
    assert result.decision(1) is None and result.released == (2,)  # its slot is not counted: it does not run
    assert result.decision(3).reasons == ("lane codex already released task 2 in this pass",)
    assert any(note.startswith("paused tasks left alone and not counted") and ": 1 (" in note for note in result.notes)
    assert not any(note.startswith("paused tasks left alone") for note in gov.tick("shadow").notes)  # said once


# -- the queue's own rules -----------------------------------------------------------------


def test_dependencies_must_all_have_succeeded(root, clock, pueue):
    pueue.add(5, "Running", started=clock() - timedelta(minutes=5), root=root)
    pueue.add(9, deps=[5], root=root)
    pueue.add(10, deps=[77], root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 4}})
    result = gov.tick("shadow")
    assert result.decision(9).reasons == ("waits for task 5 (Running)",)
    assert result.decision(10).reasons == ("waits for task 77, which is not in the queue",)
    pueue.set(5, status="Done", result={"Failed": 1})
    assert gov.tick("shadow").decision(9).reasons == ("task 5 did not succeed (Done (Failed, exit 1))",)
    pueue.set(5, result="Success")
    assert gov.tick("shadow").decision(9).action == RELEASE


def test_paused_groups_group_limits_and_delayed_stashes_are_respected(root, clock, pueue):
    pueue.groups["agents"]["parallel_tasks"] = 1  # the owner lowered it by hand
    pueue.groups["heavy"] = {"status": "Paused", "parallel_tasks": 1}
    pueue.add(1, "Running", started=clock() - timedelta(minutes=5), root=root)
    pueue.add(2, root=root)
    pueue.add(3, group="heavy", root=root)
    pueue.add(4, enqueue_at=clock() + timedelta(hours=2), root=root)
    gov = governor(root, clock, pueue, groups={"agents": "codex", "heavy": "claude"}, lanes={"codex": {"max_parallel": 3}})
    result = gov.tick("shadow")
    assert result.decision(2).reasons == ("group agents runs 1 of its 1 parallel tasks",)
    assert result.decision(3).reasons == ("group heavy is paused",)
    assert result.decision(4).action == SKIP
    assert "enqueues it by itself at 2026-01-05 14:00 UTC" in result.decision(4).reasons[0]


def test_tasks_outside_governed_groups_are_left_alone(root, clock, pueue):
    pueue.groups["misc"] = {"status": "Running", "parallel_tasks": 1}
    pueue.add(1, group="misc", root=root)
    result = governor(root, clock, pueue).tick("run")
    assert result.decisions == () and pueue.release_calls == []
    assert pueue.tasks[1]["status"] == "Stashed"


# -- shadow and run ---------------------------------------------------------------------------


def test_shadow_mode_never_calls_a_release_method(root, clock, pueue):
    pueue.groups["agents"]["parallel_tasks"] = 8
    pueue.add(1, root=root)
    pueue.add(2, "Queued", root=root)
    pueue.add(3, "Paused", started=clock() - timedelta(minutes=1), root=root)
    pueue.add(4, root=root)
    gov = governor(root, clock, pueue, client=NoReleaseClient(pueue), paused_by_governor=[3],
                   lanes={"codex": {"max_parallel": 1}})
    for _ in range(3):
        result = gov.tick("shadow")
        # the paused task is resumed before anything new is released into its lane
        assert result.released == (3,) and result.actions_taken == () and result.errors == ()
        assert result.decision(2).action == HOLD and result.decision(2).via == ""
        assert "group agents parallel is 8, lane codex cap is 1" in result.config_notes  # said once: test_config_notes.py
    assert pueue.release_calls == []


def test_run_mode_stashes_a_queued_task_it_holds(root, clock, pueue):
    pueue.add(1, "Queued", root=root)
    gov = governor(root, clock, pueue, thresholds={"ram_free_mb_min": 8000}, readings=reading(ram_used=30000))
    shadow = gov.tick("shadow")
    assert shadow.decision(1).action == HOLD and pueue.release_calls == []
    run = gov.tick("run")
    assert run.decision(1).via == "stash" and run.actions_taken == ("stash 1",)
    assert pueue.tasks[1]["status"] == "Stashed"


def test_a_queued_task_is_released_by_starting_it_by_id(root, clock, pueue):
    pueue.add(1, "Queued", root=root)
    result = governor(root, clock, pueue).tick("run")
    assert result.decision(1).via == "start" and ["start", "1"] in pueue.release_calls


def test_a_failed_release_is_reported_and_tried_again_next_tick(root, clock, pueue):
    pueue.add(1, root=root)
    pueue.failing.add("enqueue")
    gov = governor(root, clock, pueue)
    result = gov.tick("run")
    assert result.decision(1).action == RELEASE and "enqueue 1 failed" in result.decision(1).notes
    assert result.errors == ("enqueue 1 failed: enqueue 1 failed with exit code 1: Error: enqueue refused",)
    pueue.failing.clear()
    assert gov.tick("run").actions_taken == ("enqueue 1",)


def test_an_unreadable_queue_releases_nothing_and_says_why(root, clock, pueue):
    pueue.failing.add("status")
    pueue.add(1, root=root)

    def broken_status(argv, **kwargs):
        return SimpleNamespace(returncode=2, stdout="", stderr="Error: Couldn't connect to the daemon")

    gov = governor(root, clock, pueue, client=PueueClient(run=broken_status))
    result = gov.tick("run")
    assert result.decisions == () and result.actions_taken == ()
    assert result.errors[0].startswith("cannot read the queue: status --json failed with exit code 2")
    with pytest.raises(ValueError, match="mode must be one of"):
        gov.tick("turbo")


# -- guards and quota ---------------------------------------------------------------------------


def test_guard_results_refuse_hold_warn_or_require_a_file(root, clock, pueue):
    for task_id in (1, 2, 3, 4):
        pueue.add(task_id, group=f"g{task_id}", folder=folder(root, f"f{task_id}"), root=root)
        pueue.groups[f"g{task_id}"] = {"status": "Running", "parallel_tasks": 1}
    verdicts = {
        1: [("refuse", "brief has no time box")],
        2: [("hold", "waiting for a review")],
        3: [("warn", "brief is long")],
        4: [("require:APPROVED.txt", "top effort needs approval")],
    }
    seen = []

    def guard_eval(task, task_profile, snapshot):
        seen.append((task.id, task_profile.lane, snapshot.mode))
        return verdicts[task.id]

    lanes = {name: {"max_parallel": 1} for name in ("claude", "codex", "gemini", "extra")}
    lanes["extra"]["adapter"] = "fake"
    groups = {"g1": "claude", "g2": "codex", "g3": "gemini", "g4": "extra"}
    gov = governor(root, clock, pueue, groups=groups, lanes=lanes, guard_eval=guard_eval)
    result = gov.tick("shadow")
    assert (result.decision(1).action, result.decision(1).reasons) == (SKIP, ("refused by a guard: brief has no time box",))
    assert (result.decision(2).action, result.decision(2).reasons) == (HOLD, ("waiting for a review",))
    assert result.decision(3).action == RELEASE and "guard warning: brief is long" in result.decision(3).notes
    assert result.decision(4).reasons == ("needs APPROVED.txt in the task folder: top effort needs approval",)
    assert seen == [(1, "claude", "shadow"), (2, "codex", "shadow"), (3, "gemini", "shadow"), (4, "extra", "shadow")]
    (root / "work" / "f4" / "APPROVED.txt").write_text("yes", encoding="utf-8")
    assert gov.tick("shadow").decision(4).action == RELEASE


def test_a_broken_guard_holds_the_task(root, clock, pueue):
    pueue.add(1, root=root)

    def guard_eval(task, task_profile, snapshot):
        raise KeyError("rules")

    result = governor(root, clock, pueue, guard_eval=guard_eval).tick("shadow")
    assert result.decision(1).reasons == ("guard check failed: 'rules'",)


def test_quota_holds_come_from_a_pluggable_provider(root, clock, pueue):
    pueue.add(1, root=root)
    gov = governor(root, clock, pueue, holds=lambda lane, now: f"lane {lane} is out of quota" if lane == "codex" else None)
    assert gov.tick("shadow").decision(1).reasons == ("lane codex is out of quota",)

    store = SimpleNamespace(holds=lambda: {"codex": clock() + timedelta(hours=1)})
    gov = governor(root, clock, pueue, holds=queue_holds(store))
    assert gov.tick("shadow").decision(1).reasons == ("lane codex is out of quota until 2026-01-05 13:00 UTC",)


# -- decision log -------------------------------------------------------------------------------


def test_decisions_are_appended_to_the_log_once_per_change(root, clock, pueue):
    pueue.add(1, root=root)
    pueue.add(2, root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 1}})
    gov.tick("run")
    gov.tick("run")
    log = root / ".trefoil" / "governor.jsonl"
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    # the first line is the hardware reading the tick used; the second tick read the same, so none again
    assert [r.get("event") or r["decision"] for r in records] == ["reading", "parallel", "release", "hold", "hold"]
    assert records[2] == {
        "at": "2026-01-05T12:00:00.000+00:00", "mode": "run", "task": 1, "decision": "release", "lane": "codex",
        "status": "Stashed", "via": "enqueue", "reasons": [], "notes": ["no task folder in the command"],
        "taken": True, "group": "agents", "label": None,
    }
    assert records[3]["reasons"] == ["group agents runs 1 of its 1 parallel tasks", "lane codex max_parallel 1 reached",
                                     "lane codex already released task 1 in this pass"]
    assert records[4]["reasons"] == ["group agents runs 1 of its 1 parallel tasks", "lane codex max_parallel 1 reached"]
    assert (root / ".trefoil" / ".gitignore").read_text(encoding="utf-8") == "*\n"
    gov.tick("run")  # nothing changed: no decision is written again, only the tick's heartbeat line
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 6 and json.loads(lines[-1]) == {
        "at": "2026-01-05T12:00:00.000+00:00", "mode": "run", "event": "tick", "candidates": 1}
    assert "synthetic" not in log.read_text(encoding="utf-8")  # task environments never reach the log


# -- profiles and settings ------------------------------------------------------------------------


def test_profile_reads_effort_resources_and_card_from_the_task_folder(root):
    config = make_config(root, lanes={"codex": {"max_parallel": 2}})
    settings = governor_settings_from_table({"groups": {"agents": "codex"}}, config, {"executor": "codex"})
    folder(root, "alpha", resources=["# engine work", "slot:engine", "lock:engine", "ram_mb: 4000", "disk:1"], effort="High",
           brief="---\neffort: low\nresources: [slot:browser]\ncategory: tooling\nquota: {max_minutes: 45}\n---\nBuild it.\n")
    task = ExternalTask(1, "agents", "Stashed", command="python agent.py --task-dir work/alpha", path=str(root))
    result = profile(task, config, settings)
    assert result.lane == "codex" and result.seat == "executor"
    assert result.effort == "high" and result.effort_reason == "EFFORT.txt in the task folder"
    assert result.resources == ("slot:engine", "lock:engine", "ram_mb:4000")  # RESOURCES.txt wins over the card
    assert result.tags == ("tooling",) and result.estimate_minutes == 45.0
    assert result.folder == root / "work" / "alpha"
    assert len(result.notes) == 1 and result.notes[0].startswith("RESOURCES.txt: 'disk:1' has an unknown kind")


def test_profile_falls_back_to_card_then_inference_then_planner(root):
    config = make_config(root)
    rules = [{"pattern": "(?i)engine lock helper", "resources": ["slot:engine", "lock:engine"], "tags": ["engine"]},
             {"pattern": "(?i)screenshot", "tags": ["visual"]}]
    settings = governor_settings_from_table({"groups": {"agents": "codex"}, "infer": rules}, config)
    folder(root, "card", brief="---\neffort: medium\nseat: writer\nresources: [slot:browser]\n---\nUse the engine lock helper.\n")
    folder(root, "plain", brief="Call the Engine Lock Helper, then take a screenshot.\n")
    card = profile(ExternalTask(1, "agents", "Stashed", command="x --task-dir work/card", path=str(root)), config, settings)
    assert (card.effort, card.effort_reason) == ("medium", "effort in TASK.md front matter")
    assert card.resources == ("slot:browser",) and card.tags == ("engine",) and card.seat == "writer"
    plain = profile(ExternalTask(2, "agents", "Stashed", command="x --task-dir work/plain", path=str(root)), config, settings,
                    effort_tier=lambda brief, task_type, lane: ("xhigh", ["brief mentions the engine", f"lane {lane}"]))
    assert plain.resources == ("slot:engine", "lock:engine") and plain.tags == ("engine", "visual")
    assert (plain.effort, plain.effort_reason) == ("xhigh", "brief mentions the engine; lane codex")
    assert plain.estimate_minutes == 15.0


def test_two_infer_rules_with_the_same_amount_take_the_larger_value(root):
    config = make_config(root)
    rules = [{"pattern": "(?i)engine", "resources": ["ram_mb:4000", "slot:engine"]},
             {"pattern": "(?i)render", "resources": ["slot:gpu-heavy", "vram_mb:4000", "ram_mb:6000", "slot:engine"]},
             {"pattern": "(?i)bake", "resources": ["vram_mb:4000"]}]
    settings = governor_settings_from_table({"groups": {"agents": "codex"}, "infer": rules}, config)
    folder(root, "both", brief="Open the engine, render the hero shot, bake the lights.\n")
    found = profile(ExternalTask(1, "agents", "Stashed", command="x --task-dir work/both", path=str(root)), config, settings)
    assert found.resources == ("ram_mb:6000", "slot:engine", "slot:gpu-heavy", "vram_mb:4000")
    # the note is about the config's rules, not this task (D48); the same vram_mb twice needs no note
    assert found.config_notes == ("[governor.infer]: ram_mb is given more than once (4000, 6000); the larger value, "
                                  "6000, is used (conservative)",)
    assert found.notes == ()
    assert found.demands.ram_mb == 6000.0


def test_profile_without_a_folder_still_has_a_lane_and_says_why(root):
    config = make_config(root)
    settings = governor_settings_from_table({"groups": {"agents": "codex"}}, config)
    bare = profile(ExternalTask(1, "agents", "Queued", command="python tool.py"), config, settings)
    assert bare.lane == "codex" and bare.folder is None and bare.resources == () and bare.effort is None
    assert bare.notes == ("no task folder in the command",)
    missing = profile(ExternalTask(2, "other", "Queued", command="run --task-dir /nowhere/at-all"), config, settings)
    assert missing.lane is None and missing.notes == (f"task folder {Path('/nowhere/at-all')} does not exist",)
    custom = GovernorSettings(groups={"agents": "codex"}, folder_pattern=r'--dir "([^"]+)"')
    quoted = profile(ExternalTask(3, "agents", "Queued", command='run --dir "work/with space"', path=str(root)), config, custom)
    assert quoted.folder == root / "work" / "with space"


def test_governor_settings_list_every_problem(root):
    config = make_config(root)
    with pytest.raises(ConfigError) as caught:
        governor_settings_from_table(
            {"groups": {"agents": "nobody", "other": 3}, "folder_pattern": "no-group", "warmup_seconds": -5,
             "stash_held_queued": "yes", "paused_by_governor": ["1"], "brief_files": ["../outside.md"],
             "infer": [{"pattern": "(", "resources": ["disk:1"]}, {"pattern": "x"}], "colour": "blue"},
            config,
        )
    assert caught.value.problems == [
        "[governor] unknown key 'colour'",
        "[governor.groups] agents names an unknown lane 'nobody'",
        "[governor.groups] other must name a lane",
        "[governor] folder_pattern needs one capture group for the folder",
        "[governor] brief_files must be a list of file names inside the task folder",
        "[governor] warmup_seconds must be a number from 0 to 86400",
        "[governor] stash_held_queued must be true or false",
        "[governor] paused_by_governor must be a list of task ids",
        "[governor.infer] rule 1 pattern is not a valid regular expression: missing ), unterminated subpattern at position 0",
        "[governor.infer] rule 1 'disk:1' has an unknown kind 'disk' (kinds: slot, lock, ram_mb, vram_mb)",
        "[governor.infer] rule 2 adds no resources and no tags",
    ]


def test_governor_settings_load_from_trefoil_toml(root):
    (root / "trefoil.toml").write_text(
        '[lanes.codex]\nmax_parallel = 2\n\n[governor]\nwarmup_seconds = 30\n\n[governor.groups]\nagents = "codex"\n\n'
        '[governor.infer.engine]\npattern = "engine"\nresources = ["slot:engine"]\n\n[seats.writer]\nlane = "claude"\n',
        encoding="utf-8",
    )
    from trefoil.config import load_config

    settings = load_governor_settings(load_config(root))
    assert settings.groups == {"agents": "codex"} and settings.warmup_seconds == 30.0
    assert settings.infer == (InferRule("engine", ("slot:engine",), (), "engine"),)
    assert settings.seats == {"claude": "writer"}


def test_guard_hits_and_planner_choices_from_other_modules_are_understood(root, clock, pueue):
    pueue.add(1, folder=folder(root, "h1"), root=root)
    hits = [
        SimpleNamespace(action="require:OK.txt", effect="pass", describe=lambda: "approved by OK.txt"),
        SimpleNamespace(action="hold", effect="hold", describe=lambda: "busy-guard [hold]: wait (evidence)"),
    ]
    result = governor(root, clock, pueue, guard_eval=lambda task, task_profile, snapshot: hits).tick("shadow")
    assert result.decision(1).reasons == ("busy-guard [hold]: wait (evidence)",)

    config = make_config(root)
    settings = governor_settings_from_table({"groups": {"agents": "codex"}}, config)
    choice = SimpleNamespace(effort="medium", reasons=("default tier medium",))
    task = ExternalTask(1, "agents", "Stashed", command="x --task-dir work/h1", path=str(root))
    chosen = profile(task, config, settings, effort_tier=lambda brief, task_type, lane: choice)
    assert (chosen.effort, chosen.effort_reason) == ("medium", "default tier medium")


def test_a_governor_is_wired_from_trefoil_toml(root, clock, pueue):
    (root / "trefoil.toml").write_text(
        '[lanes.codex]\nmax_parallel = 1\n\n[governor]\npueue_exe = "pueue-x"\npueue_config = "queue/pueue.yml"\n\n'
        '[governor.groups]\nagents = "codex"\n\n[resources]\nram_reserve_mb = 1000\n\n[resources.slots]\nengine = 2\n\n'
        '[resources.locks.engine]\npath = "locks/engine.lock"\nformat = "pid|owner|iso"\n',
        encoding="utf-8",
    )
    from trefoil.config import load_config
    from trefoil.governor import make_client

    config = load_config(root)
    gov = Governor.from_config(config, client=PueueClient(run=pueue), backend=FakeBackend(reading()), clock=clock)
    assert gov.settings.groups == {"agents": "codex"} and gov.resource_settings.capacity("engine") == 2
    assert gov.lock_specs == (LockSpec("engine", root / "locks" / "engine.lock", PID_OWNER_ISO),)
    pueue.add(1, root=root)
    assert gov.tick("shadow").released == (1,)

    client = make_client(config, gov.settings, run=pueue)
    assert client.exe == "pueue-x" and client.env["PUEUE_CONFIG_PATH"] == str(root / "queue" / "pueue.yml")


# -- review fixes -------------------------------------------------------------------------------


def test_run_mode_stashes_a_queued_task_a_guard_refuses_so_the_queue_cannot_start_it(root, clock, pueue):
    pueue.add(1, "Running", started=clock() - timedelta(minutes=5), root=root)
    pueue.add(2, "Queued", root=root)  # added without --stashed
    gov = governor(root, clock, pueue, guard_eval=lambda task, task_profile, snapshot: (
        [("refuse", "brief has no time box")] if task.id == 2 else []))
    result = gov.tick("run")
    assert result.decision(2).action == SKIP and result.decision(2).via == "stash"
    assert result.decision(2).reasons == ("refused by a guard: brief has no time box",)
    assert ["stash", "2"] in pueue.release_calls
    pueue.set(1, status="Done", result="Success")
    pueue.schedule()  # the queue's own scheduler: a stashed task is never started by it
    assert pueue.tasks[2]["status"] == "Stashed"


def test_an_impossible_date_in_any_brief_does_not_stop_the_tick(root, clock):
    pueue = FakePueue(clock, {"agents": 2, "other": 1})
    pueue.add(1, folder=folder(root, "fine", brief="Do it.\n"), root=root)
    pueue.add(2, group="other", folder=folder(root, "typo", brief="---\ndeadline: 2026-02-30\n---\nDo it.\n"), root=root)
    pueue.add(3, folder=folder(root, "typo2", brief="---\ncount: !!int abc\n---\nDo it.\n"), root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 3}})
    result = gov.tick("run")
    assert result.released[0] == 1 and result.errors == ()
    assert any(note.startswith("front matter of TASK.md is not valid YAML") for note in result.decision(3).notes)


def test_a_task_whose_folder_cannot_be_profiled_is_held_and_the_rest_go_on(root, clock, pueue, monkeypatch):
    import trefoil.governor as governor_module

    real = governor_module.profile

    def flaky(task, *args, **kwargs):
        if task.id == 2:
            raise RecursionError("maximum recursion depth exceeded")
        return real(task, *args, **kwargs)

    monkeypatch.setattr(governor_module, "profile", flaky)
    pueue.add(1, root=root)
    pueue.add(2, "Queued", root=root)
    result = governor(root, clock, pueue).tick("run")
    assert result.decision(1).action == RELEASE
    assert result.decision(2).action == HOLD and result.decision(2).via == "stash"
    assert result.decision(2).reasons == (
        "its task folder could not be read: RecursionError: maximum recursion depth exceeded",)


def test_a_paused_task_holds_no_group_or_lane_slot(root, clock, pueue):
    pueue.add(1, "Running", started=clock() - timedelta(minutes=5), root=root)
    pueue.add(2, "Paused", started=clock() - timedelta(hours=1), root=root)  # paused by the owner
    pueue.add(3, "Queued", root=root)
    pueue.add(4, root=root)
    gov = governor(root, clock, pueue)  # group parallel 2, lane cap 2
    result = gov.tick("run")
    assert result.released == (3,) and ["start", "3"] in pueue.release_calls  # one running of two: room for one
    assert result.decision(4).reasons[:2] == ("group agents runs 2 of its 2 parallel tasks", "lane codex max_parallel 2 reached")
    clock.advance(minutes=2)
    assert gov.tick("run").released == ()  # 1 and 3 run: the lane is full; the paused task does not count
    assert len(pueue.running()) == 2


def test_a_quoted_task_folder_with_a_space_is_read(root, clock, pueue):
    spaced = root / "my tasks" / "e1"
    spaced.mkdir(parents=True)
    (spaced / "RESOURCES.txt").write_text("slot:engine\nlock:engine\n", encoding="utf-8")
    lock = root / "engine.lock"
    lock.write_text("777|outside-tool|2026-01-05T11:00:00Z", encoding="utf-8")
    pueue.add(1, root=root)
    pueue.tasks[1]["command"] = f'python agent.py --task-dir "{spaced}"'
    pueue.add(2, root=root)
    pueue.tasks[2]["command"] = "python agent.py --task-dir work/never-made"
    gov = governor(root, clock, pueue, lock_specs=[LockSpec("engine", lock, PID_OWNER_ISO)], pid_alive=lambda pid: True)
    result = gov.tick("run")
    assert gov.last_profiles[1].folder == spaced and gov.last_profiles[1].resources == ("slot:engine", "lock:engine")
    assert result.decision(1).reasons == ("lock engine is held by 'outside-tool' since 2026-01-05 11:00 UTC",)
    assert result.decision(2).action == HOLD
    assert result.decision(2).reasons[0].startswith(f"task folder {root / 'work' / 'never-made'} named in the command does not exist")


def test_a_lock_named_after_a_task_that_never_ran_still_holds_it(root, clock, pueue):
    lock = root / "engine.lock"
    lock.write_text("4321|level-03|2026-01-05T11:00:00Z", encoding="utf-8")  # an earlier attempt's child still holds it
    pueue.add(1, label="level-03", folder=folder(root, "level-03", ["slot:engine", "lock:engine"]), root=root)
    gov = governor(root, clock, pueue, lock_specs=[LockSpec("engine", lock, PID_OWNER_ISO)], pid_alive=lambda pid: True)
    result = gov.tick("run")
    assert result.decision(1).action == HOLD
    assert result.decision(1).reasons == ("lock engine is held by 'level-03' since 2026-01-05 11:00 UTC",)


def test_a_task_paused_on_the_governors_behalf_is_resumed_once_even_across_restarts(root, clock, pueue):
    pueue.add(7, "Paused", started=clock() - timedelta(hours=1), root=root)
    first = governor(root, clock, pueue, table={"paused_by_governor": [7]})
    assert first.tick("run").decision(7).via == "start"
    pueue.set(7, status="Paused")  # the owner pauses it by hand afterwards
    clock.advance(minutes=2)
    assert first.tick("run").decision(7) is None
    second = governor(root, clock, pueue, table={"paused_by_governor": [7]})  # the governor restarted
    result = second.tick("run")
    assert result.decision(7) is None
    assert ("paused tasks left alone and not counted against any group or lane limit: 7 (paused again after the "
            "governor resumed it once)") in result.notes
    assert pueue.release_calls.count(["start", "7"]) == 1


def test_an_owners_lower_group_parallel_is_never_raised(root, clock, pueue):
    pueue.groups["agents"]["parallel_tasks"] = 1  # the owner keeps it at 1
    result = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 2}}).tick("run")
    assert ["parallel", "--group", "agents", "2"] not in pueue.release_calls
    assert any(note.startswith("group agents parallel 1 is below lane codex cap 2; left alone") for note in result.notes)
    pueue.groups["agents"]["parallel_tasks"] = 0  # unlimited: lowered to the cap
    governor(root, clock, pueue, lanes={"codex": {"max_parallel": 2}}).tick("run")
    assert ["parallel", "--group", "agents", "2"] in pueue.release_calls
    pueue.groups["agents"]["parallel_tasks"] = 1
    governor(root, clock, pueue, lanes={"codex": {"max_parallel": 3}}, table={"raise_parallel": True}).tick("run")
    assert ["parallel", "--group", "agents", "3"] in pueue.release_calls  # only with raise_parallel = true


def test_a_gpu_task_waits_when_the_gpu_probe_fails(root, clock, pueue):
    pueue.add(1, folder=folder(root, "render", ["vram_mb:6000"]), root=root)
    blind = HardwareReading(5.0, 4000.0, 32000.0, gpus=(), gpu_note="nvidia-smi did not answer within 10 s")
    result = governor(root, clock, pueue, thresholds={"gpu_vram_used_mb_max": 6000}, readings=blind).tick("run")
    assert result.decision(1).action == HOLD
    assert result.decision(1).reasons == ("no GPU reading (nvidia-smi did not answer within 10 s); the VRAM limits "
                                          "cannot be checked, so GPU work waits",)
    config = make_config(root, lanes={"codex": {"max_parallel": 2}}, hardware={"gpu_probe": "none"})
    settings = governor_settings_from_table({"groups": {"agents": "codex"}}, config)
    off = Governor(config, PueueClient(run=pueue), FakeBackend(blind), clock, settings=settings).tick("shadow")
    assert off.decision(1).action == RELEASE  # the owner switched GPU readings off: a note, not a hold
    assert any(note.startswith("GPU checks skipped") for note in off.decision(1).notes)


def test_the_candidate_order_hook_decides_who_goes_first(root, clock):
    pueue = FakePueue(clock, {"a": 1, "b": 1})
    pueue.add(1, group="a", folder=folder(root, "x", ["slot:engine"]), root=root)
    pueue.add(2, group="b", folder=folder(root, "y", ["slot:engine"]), root=root)
    lanes = {"codex": {"max_parallel": 1}, "claude": {"max_parallel": 1}}
    gov = governor(root, clock, pueue, groups={"a": "codex", "b": "claude"}, lanes=lanes,
                   order=lambda candidates, profiles, now: [2, 1])
    result = gov.tick("shadow")
    assert result.released == (2,) and result.decision(1).reasons == ("slot engine is full (1 of 1 in use)",)
    broken = governor(root, clock, pueue, groups={"a": "codex", "b": "claude"}, lanes=lanes,
                      order=lambda candidates, profiles, now: 1 / 0)
    result = broken.tick("shadow")
    assert result.released == (1,) and any(note.startswith("candidate order fell back") for note in result.notes)


# -- paused tasks: only running tasks hold slots (first shadow run, F1) ------------------------


def test_paused_tasks_on_the_governors_behalf_never_deadlock_the_lane(root, clock):
    """Three running, three paused on the governor's behalf, nine stashed, cap 3: before the
    fix the paused tasks held three of three slots and were refused by guards, so nothing moved."""
    pueue = FakePueue(clock, {"agents": 3})
    for task_id in (1, 2, 3):
        pueue.add(task_id, "Running", started=clock() - timedelta(minutes=20), root=root)
    for task_id in (4, 5, 6):
        pueue.add(task_id, "Paused", started=clock() - timedelta(hours=1), root=root)
    for task_id in range(7, 16):
        pueue.add(task_id, root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 3}}, paused_by_governor=[4, 5, 6])
    first = gov.tick("run")
    assert first.released == ()
    assert first.decision(4).reasons == ("group agents runs 3 of its 3 parallel tasks", "lane codex max_parallel 3 reached")
    assert "lane codex resumes paused tasks 4, 5, 6 before it releases new work" in first.decision(7).reasons
    peak, order = 0, []
    for step in range(40):
        if step % 2 == 0 and pueue.running():
            pueue.set(pueue.running()[0]["id"], status="Done", result="Success")
        order += list(gov.tick("run").released)
        pueue.schedule()
        peak = max(peak, len(pueue.running()))
        clock.advance(seconds=30)
    assert peak == 3  # the cap holds across resumes and new releases
    assert order[:3] == [4, 5, 6]  # every paused task is resumed before anything new starts
    assert sorted(order) == list(range(4, 16))  # nothing is stuck


def test_guards_are_not_run_on_a_paused_task_the_governor_resumes(root, clock, pueue):
    pueue.add(1, "Paused", folder=folder(root, "p1"), started=clock() - timedelta(hours=1), root=root)
    pueue.add(2, folder=folder(root, "s2"), root=root)
    pueue.add(3, "Paused", started=clock() - timedelta(hours=1), root=root)
    pueue.tasks[3]["command"] = "python agent.py --task-dir work/gone"  # its folder was cleaned up meanwhile
    seen = []

    def guard_eval(task, task_profile, snapshot):
        seen.append(task.id)
        return [("refuse", "every brief here would be refused")]

    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 3}}, paused_by_governor=[1, 3],
                   guard_eval=guard_eval)
    result = gov.tick("run")
    assert result.decision(1).action == RELEASE and result.decision(1).via == "start"
    assert result.decision(3).reasons == ("lane codex already released task 1 in this pass",)  # not held for its folder
    assert any("does not exist" in note and "resumed on the caps, the hardware and the locks alone" in note
               for note in result.decision(3).notes)
    assert result.decision(2).action == SKIP and seen == [2]  # only the new task met the guards
    clock.advance(seconds=30)
    assert gov.tick("run").decision(3).via == "start" and seen == [2, 2]


def test_a_resume_goes_before_new_work_and_the_cap_holds_across_both(root, clock, pueue):
    pueue.add(1, "Running", started=clock() - timedelta(minutes=5), root=root)
    pueue.add(2, "Paused", started=clock() - timedelta(hours=1), root=root)
    pueue.add(3, priority=10, root=root)  # a higher priority does not jump a resume
    pueue.add(4, root=root)
    gov = governor(root, clock, pueue, paused_by_governor=[2])  # group parallel 2, lane cap 2
    first = gov.tick("run")
    assert first.released == (2,) and first.decisions[0].task_id == 2
    assert first.decision(3).reasons == ("group agents runs 2 of its 2 parallel tasks", "lane codex max_parallel 2 reached",
                                         "lane codex already released task 2 in this pass")
    for _ in range(4):
        pueue.schedule()
        assert len(pueue.running()) == 2
        assert gov.tick("run").released == ()
        clock.advance(seconds=30)
    pueue.set(1, status="Done", result="Success")
    assert gov.tick("run").released == (3,)
    pueue.schedule()
    assert len(pueue.running()) == 2 and gov.tick("run").released == ()


def test_a_paused_task_held_by_more_than_a_slot_does_not_hold_its_lane_back(root, clock):
    pueue = FakePueue(clock, {"agents": 3, "writers": 2})
    lock = root / "engine.lock"
    lock.write_text("777|outside-tool|2026-01-05T11:00:00Z", encoding="utf-8")
    pueue.add(1, "Paused", folder=folder(root, "p1", ["lock:engine"]), started=clock() - timedelta(hours=1), root=root)
    pueue.add(2, folder=folder(root, "s2"), root=root)
    pueue.add(3, group="writers", folder=folder(root, "w3"), root=root)
    gov = governor(root, clock, pueue, groups={"agents": "codex", "writers": "claude"},
                   lanes={"codex": {"max_parallel": 3}, "claude": {"max_parallel": 2}},
                   lock_specs=[LockSpec("engine", lock, PID_OWNER_ISO)], pid_alive=lambda pid: True, paused_by_governor=[1])
    result = gov.tick("shadow")
    assert result.decision(1).reasons == ("lock engine is held by 'outside-tool' since 2026-01-05 11:00 UTC",)
    # a free lane slot would not let task 1 resume (the lock would still be held), so new work may start
    assert "new work in its lane may start meanwhile" in " ".join(result.decision(1).notes)
    assert result.released == (2, 3)
    lock.unlink()
    second = gov.tick("shadow")
    assert second.released == (1, 3)  # once only a slot is missing, the resume goes first again
    assert second.decision(2).reasons == ("lane codex already released task 1 in this pass",)


def test_a_paused_task_waiting_on_a_named_slot_lets_other_work_use_the_lane(root, clock):
    pueue = FakePueue(clock, {"agents": 3})
    pueue.add(1, "Running", folder=folder(root, "r1", ["slot:gpu-heavy"]), started=clock() - timedelta(hours=1), root=root)
    pueue.add(2, "Paused", folder=folder(root, "p2", ["slot:gpu-heavy"]), started=clock() - timedelta(hours=2), root=root)
    pueue.add(3, folder=folder(root, "light"), root=root)
    pueue.add(4, folder=folder(root, "heavy", ["slot:gpu-heavy"]), root=root)
    gov = governor(root, clock, pueue, groups={"agents": "codex"}, lanes={"codex": {"max_parallel": 3}},
                   paused_by_governor=[2])
    result = gov.tick("shadow")
    assert "slot gpu-heavy is full" in " ".join(result.decision(2).reasons)
    assert result.released == (3,)  # light work uses the free lane slot
    assert "slot gpu-heavy is full" in " ".join(result.decision(4).reasons)  # it does not jump the paused task
