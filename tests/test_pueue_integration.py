"""Governor mode against a real pueue daemon.

Marked ``integration``: skipped unless ``TREFOIL_PUEUE_DIR`` names a folder that holds the
``pueue`` and ``pueued`` executables (``pueue.exe`` and ``pueued.exe`` on Windows); with
``TREFOIL_PUEUE_REQUIRED`` set as well, as in CI, missing executables fail instead of skipping. Each test
starts its own daemon with a temp config, so nothing reaches a queue the machine already has.
The hardware stays fake; no test reaches the network. How to run it: docs/STATUS.md.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import Capture
from trefoil.cli import Services, main
from trefoil.executors.pueue import PAUSED, PueueClient, parse_status
from trefoil.hardware import GpuReading, HardwareReading
from trefoil.hardware.fake import FakeBackend

pytestmark = pytest.mark.integration

WINDOWS = sys.platform == "win32"
LANE_CAP = 2
# what Trefoil may ask of the queue in governor mode; anything else (pause, kill, restart, ...) fails the test
RELEASE_VERBS = {"status", "log", "enqueue", "start", "stash", "parallel"}
READ_VERBS = {"status", "log"}
TIME_BOX = "TIME BOX: 30 minutes from the run's own start."


def _exe(name: str) -> Path:
    folder = Path(os.environ.get("TREFOIL_PUEUE_DIR", ""))
    return folder / (f"{name}.exe" if WINDOWS else name)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _sleep_command(seconds: int, folder: str) -> str:
    """A task that only waits; the trailing comment carries the task folder for the governor."""
    wait = f"Start-Sleep -Seconds {seconds}" if WINDOWS else f"sleep {seconds}"
    return f"{wait} # --task-dir work/{folder}"


class Daemon:
    """One pueued with its own config and folders, and a pueue client for the test's own calls."""

    def __init__(self, base: Path):
        self.base = base
        data, runtime = base / "data", base / "run"
        data.mkdir(parents=True)
        runtime.mkdir()
        lines = ["shared:", f"  pueue_directory: '{data}'", f"  runtime_directory: '{runtime}'"]
        if WINDOWS:
            lines += ["  use_unix_socket: false", "  host: '127.0.0.1'", f"  port: '{_free_port()}'"]
        else:
            lines += ["  use_unix_socket: true", f"  unix_socket_path: '{runtime / 'pueue.socket'}'"]
        self.config = base / "pueue.yml"
        self.config.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.log = open(base / "pueued.log", "wb")
        self.process = subprocess.Popen([str(_exe("pueued")), "-c", str(self.config)],
                                        stdout=self.log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 30
        while True:
            try:
                self.status()
                break
            except (subprocess.CalledProcessError, ValueError):
                if self.process.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(f"pueued did not start; see {base / 'pueued.log'}")
                time.sleep(0.2)

    def pueue(self, *args: str) -> str:
        completed = subprocess.run([str(_exe("pueue")), "-c", str(self.config), *args], capture_output=True,
                                   text=True, timeout=30, check=True)
        return completed.stdout

    def status(self) -> dict:
        return json.loads(self.pueue("status", "--json"))

    def tasks(self) -> dict:
        """Task id -> (status, group, start), with the status variant's name only."""
        out = {}
        for key, raw in self.status()["tasks"].items():
            status = raw["status"]
            name = status if isinstance(status, str) else next(iter(status))
            inner = status.get(name) if isinstance(status, dict) else None
            start = raw.get("start") or (inner.get("start") if isinstance(inner, dict) else None)  # 3.x | 4.x
            out[int(key)] = (name, raw["group"], start)
        return out

    def running(self, group: str) -> list[int]:
        return [task_id for task_id, (name, in_group, _) in self.tasks().items() if name == "Running" and in_group == group]

    def add(self, command: str, group: str, *, stashed: bool, root: Path) -> int:
        args = ["add", "--print-task-id", "--group", group, "--working-directory", str(root)]
        if stashed:
            args.append("--stashed")
        return int(self.pueue(*args, "--", command).strip())

    def wait_for(self, check, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        while not check():
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out; queue: {self.tasks()}")
            time.sleep(0.2)

    def stop(self) -> None:
        try:
            self.pueue("kill", "--all")  # the test's own sleep tasks, so no child outlives the daemon
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            pass
        try:
            self.pueue("shutdown")
            self.process.wait(timeout=15)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            self.process.terminate()  # the daemon this test started, never another one
            self.process.wait(timeout=15)
        finally:
            self.log.close()


@pytest.fixture
def daemon(tmp_path):
    if not (_exe("pueue").is_file() and _exe("pueued").is_file()):
        missing = f"no pueue and pueued in TREFOIL_PUEUE_DIR ({os.environ.get('TREFOIL_PUEUE_DIR', '')!r})"
        if os.environ.get("TREFOIL_PUEUE_REQUIRED"):  # CI: a missing binary fails the job instead of skipping
            pytest.fail(missing)
        pytest.skip(missing)
    started = Daemon(tmp_path / "pueue")
    yield started
    started.stop()


def _reading(ram_used: float) -> HardwareReading:
    gpu = GpuReading(0, "Fake GPU", 1000.0, 16000.0, temperature_c=40.0, power_w=30.0)
    return HardwareReading(5.0, ram_used, 32000.0, gpus=(gpu,))


IDLE = _reading(4000.0)
BUSY = _reading(30000.0)  # 2000 MB free, under the 8000 MB limit below


class Governor:
    """``trefoil gov run|shadow --once`` in this process, against the test's daemon, with fake hardware."""

    def __init__(self, root: Path, daemon: Daemon, group: str, extra: str = ""):
        self.root = root
        self.daemon = daemon
        self.reading = IDLE
        self.calls: list[list[str]] = []
        (root / "trefoil.toml").write_text(
            "[lanes.codex]\n"
            f"max_parallel = {LANE_CAP}\n\n"
            "[governor]\n"
            f"pueue_exe = '{_exe('pueue')}'\n"
            f"pueue_config = '{daemon.config}'\n\n"
            "[governor.groups]\n"
            f"{group} = 'codex'\n\n"
            "[hardware]\n"
            "gpu_probe = 'none'\n\n"
            "[hardware.thresholds]\n"
            "ram_free_mb_min = 8000\n"
            f"{extra}",
            encoding="utf-8",
        )

    def run_pueue(self, argv, **kwargs):
        self.calls.append([str(arg) for arg in argv[1:]])
        return subprocess.run(argv, **kwargs)

    def verbs(self) -> set[str]:
        return {call[0] for call in self.calls}

    def tick(self, mode: str = "run") -> tuple[int, str, str]:
        capture = Capture()
        services = Services(
            backend=lambda config: FakeBackend(lambda: self.reading),
            adapters=lambda config: {},
            out=capture.out,
            err=capture.err,
            pueue_run=self.run_pueue,
            processes=lambda: [],
            commit_percent=lambda: None,
        )
        code = main(["--project", str(self.root), "gov", mode, "--once"], services)
        return code, capture.out.getvalue(), capture.err.getvalue()

    def ticks(self, count: int, mode: str = "run", pause: float = 0.7) -> list[int]:
        """Run ``count`` ticks with a short wait between them; the most running at any check."""
        seen = []
        for _ in range(count):
            code, out, err = self.tick(mode)
            assert code == 0, (out, err)
            time.sleep(pause)
            seen.append(len(self.daemon.running("lanea")))
        return seen


def _folders(root: Path, names: list[str]) -> None:
    for name in names:
        folder = root / "work" / name
        folder.mkdir(parents=True)
        (folder / "TASK.md").write_text(f"# {name}\n\nWait, then stop.\n{TIME_BOX}\n", encoding="utf-8")
        (folder / "EFFORT.txt").write_text("low\n", encoding="utf-8")


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    return root


def test_releases_stay_within_the_lane_cap_and_never_stop_a_running_task(project, daemon):
    daemon.pueue("group", "add", "lanea")
    daemon.pueue("parallel", "--group", "lanea", "5")
    names = [f"t{n}" for n in range(5)]
    _folders(project, names)
    ids = [daemon.add(_sleep_command(120, name), "lanea", stashed=True, root=project) for name in names]
    gov = Governor(project, daemon, "lanea")

    seen = gov.ticks(6)

    assert max(seen) <= LANE_CAP
    assert seen[-1] == LANE_CAP, seen
    starts = {task_id: start for task_id, (name, _, start) in daemon.tasks().items() if name == "Running"}
    seen += gov.ticks(3)
    assert max(seen) <= LANE_CAP
    after = daemon.tasks()
    for task_id, start in starts.items():  # still running, never restarted
        assert after[task_id][0] == "Running" and after[task_id][2] == start
    assert gov.verbs() <= RELEASE_VERBS, gov.calls
    assert sum(after[task_id][0] == "Stashed" for task_id in ids) == len(ids) - LANE_CAP


def test_holds_on_a_hardware_limit_and_releases_when_it_clears(project, daemon):
    daemon.pueue("group", "add", "lanea")
    daemon.pueue("parallel", "--group", "lanea", "5")
    _folders(project, ["a", "b", "c"])
    for name in ["a", "b", "c"]:
        daemon.add(_sleep_command(120, name), "lanea", stashed=True, root=project)
    gov = Governor(project, daemon, "lanea")
    gov.reading = BUSY

    assert gov.ticks(3) == [0, 0, 0]
    log = [json.loads(line) for line in (project / ".trefoil" / "governor.jsonl").read_text().splitlines()]
    held = [row for row in log if row.get("decision") == "hold"]
    assert held and all(any("RAM" in reason or "ram" in reason for reason in row["reasons"]) for row in held), held

    gov.reading = IDLE
    seen = gov.ticks(5)
    assert max(seen) <= LANE_CAP and seen[-1] == LANE_CAP, seen
    assert gov.verbs() <= RELEASE_VERBS, gov.calls


def test_held_queued_tasks_are_stashed_again(project, daemon):
    daemon.pueue("group", "add", "lanea")
    daemon.pueue("pause", "--group", "lanea")  # so the queue cannot start them before the governor sees them
    _folders(project, ["q1", "q2"])
    ids = [daemon.add(_sleep_command(120, name), "lanea", stashed=False, root=project) for name in ["q1", "q2"]]
    assert {daemon.tasks()[task_id][0] for task_id in ids} == {"Queued"}
    gov = Governor(project, daemon, "lanea")
    gov.reading = BUSY

    gov.ticks(2)

    assert {daemon.tasks()[task_id][0] for task_id in ids} == {"Stashed"}
    assert ["stash", str(ids[0])] in gov.calls and ["stash", str(ids[1])] in gov.calls
    assert gov.verbs() <= RELEASE_VERBS, gov.calls


def test_shadow_mode_changes_nothing(project, daemon):
    daemon.pueue("group", "add", "lanea")
    daemon.pueue("parallel", "--group", "lanea", "5")
    _folders(project, ["s1", "s2", "s3"])
    for name in ["s1", "s2", "s3"]:
        daemon.add(_sleep_command(120, name), "lanea", stashed=True, root=project)
    daemon.add(_sleep_command(120, "s1"), "lanea", stashed=False, root=project)  # queued: starts by itself
    daemon.wait_for(lambda: len(daemon.running("lanea")) == 1)
    before = daemon.status()
    gov = Governor(project, daemon, "lanea")

    gov.ticks(4, mode="shadow")

    after = daemon.status()
    assert after["groups"] == before["groups"]
    assert {key: raw["status"] for key, raw in after["tasks"].items()} == {
        key: raw["status"] for key, raw in before["tasks"].items()}
    assert gov.verbs() <= READ_VERBS, gov.calls
    assert (project / ".trefoil" / "governor.jsonl").is_file()


def test_a_paused_task_is_left_alone(project, daemon):
    daemon.pueue("group", "add", "lanea")
    _folders(project, ["p1"])
    task_id = daemon.add(_sleep_command(120, "p1"), "lanea", stashed=False, root=project)
    daemon.wait_for(lambda: daemon.tasks()[task_id][0] == "Running")
    daemon.pueue("pause", str(task_id))
    daemon.wait_for(lambda: daemon.tasks()[task_id][0] == "Paused")
    gov = Governor(project, daemon, "lanea")

    gov.ticks(3)

    assert daemon.tasks()[task_id][0] == "Paused"
    assert ["start", str(task_id)] not in gov.calls
    assert gov.verbs() <= RELEASE_VERBS, gov.calls


def test_force_start_in_a_paused_group_starts_by_id_and_never_resumes_the_group(project, daemon):
    daemon.pueue("group", "add", "lanea")
    daemon.pueue("parallel", "--group", "lanea", "5")
    _folders(project, ["owner", "f1", "f2", "f3"])
    owner = daemon.add(_sleep_command(120, "owner"), "lanea", stashed=False, root=project)
    daemon.wait_for(lambda: daemon.tasks()[owner][0] == "Running")
    daemon.pueue("pause", "--group", "lanea")  # the group and its running task
    daemon.wait_for(lambda: daemon.tasks()[owner][0] == "Paused")
    ids = [daemon.add(_sleep_command(120, name), "lanea", stashed=True, root=project) for name in ["f1", "f2", "f3"]]
    gov = Governor(project, daemon, "lanea", extra="\n[governor.groups_paused]\nlanea = 'force-start'\n")

    seen = gov.ticks(5)

    assert max(seen) <= LANE_CAP and seen[-1] == LANE_CAP, seen
    after = daemon.tasks()
    assert daemon.status()["groups"]["lanea"]["status"] == "Paused"  # pueue start <id> leaves the group paused
    assert after[owner][0] == "Paused"  # the group's paused task is never resumed
    assert sum(after[task_id][0] == "Stashed" for task_id in ids) == len(ids) - LANE_CAP
    assert [call for call in gov.calls if call[0] == "start"] == [
        ["start", str(task_id)] for task_id in ids if after[task_id][0] == "Running"]
    assert not any(call[0] == "enqueue" for call in gov.calls)  # started directly, never queued first
    assert gov.verbs() <= RELEASE_VERBS, gov.calls


def test_status_variants_of_this_pueue_version_parse(project, daemon):
    daemon.pueue("group", "add", "lanea")
    ok = daemon.add("echo first-line; echo last-line", "default", stashed=False, root=project)
    failed = daemon.add("exit 3", "default", stashed=False, root=project)
    waiting = daemon.add(_sleep_command(120, "v1"), "lanea", stashed=False, root=project)
    stashed = daemon.add(_sleep_command(120, "v2"), "lanea", stashed=True, root=project)
    daemon.wait_for(lambda: daemon.tasks()[failed][0] == "Done" and daemon.tasks()[waiting][0] == "Running")
    daemon.pueue("pause", str(waiting))
    daemon.wait_for(lambda: daemon.tasks()[waiting][0] == "Paused")

    raw = daemon.pueue("status", "--json")
    tasks, groups = parse_status(raw)
    by_id = {task.id: task for task in tasks}
    assert by_id[ok].succeeded
    assert not by_id[failed].succeeded and by_id[failed].exit_code == 3
    assert by_id[waiting].status == PAUSED
    assert by_id[stashed].status == "Stashed"
    assert groups["lanea"].parallel == 1

    # the same through the client the governor uses
    client = PueueClient(str(_exe("pueue")), config_path=daemon.config)
    assert {task.id for task in client.status()} == {ok, failed, waiting, stashed}
    # `pueue log ID --json --lines N` of this version: the client returns the task's own output
    assert client.log(ok, lines=1).strip() == "last-line"
    assert "first-line" in client.log(ok, lines=5)
