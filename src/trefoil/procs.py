"""Process identity and termination, limited to processes Trefoil started itself.

A pid alone is not an identity: the OS reuses pids. Trefoil pairs every pid with
the process start time and only ever signals a child it holds a handle for.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass

import psutil

_START_TOLERANCE_S = 1.0


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    started: float  # epoch seconds, as reported by the OS

    @classmethod
    def current(cls) -> "ProcessIdentity":
        me = psutil.Process()
        return cls(pid=me.pid, started=me.create_time())

    @classmethod
    def of(cls, pid: int) -> "ProcessIdentity | None":
        try:
            return cls(pid=pid, started=psutil.Process(pid).create_time())
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return None


def is_alive(identity: ProcessIdentity | None) -> bool:
    """True when the very same process (pid and start time) is still running."""
    if identity is None:
        return False
    try:
        process = psutil.Process(identity.pid)
        if abs(process.create_time() - identity.started) > _START_TOLERANCE_S:
            return False
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False


def terminate_own_child(child: subprocess.Popen, grace_s: float = 5.0) -> None:
    """Stop a child this process spawned, together with that child's descendants.

    The process tree is discovered from the ``Popen`` handle, so nothing outside
    Trefoil's own subtree can be reached.
    """
    try:
        root = psutil.Process(child.pid)
        family = root.children(recursive=True) + [root]
    except psutil.NoSuchProcess:
        return
    for process in family:
        try:
            process.terminate()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(family, timeout=grace_s)
    for process in alive:
        try:
            process.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(alive, timeout=grace_s)
