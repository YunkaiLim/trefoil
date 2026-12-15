"""Shared test helpers. Everything here is offline: fake hardware, fake agents, temp directories."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from trefoil.cards import TaskCard, parse_card
from trefoil.config import Config, config_from_dict
from trefoil.jobqueue import JobQueue

requires_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

_REAL_POPEN = subprocess.Popen
_FORBIDDEN_PROGRAMS = {"pueue", "pueued"}
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


class _GuardedPopen(_REAL_POPEN):
    """``subprocess.Popen`` that refuses the real queue: governor tests use fakes only."""

    def __init__(self, args, *rest, **kwargs):
        program = args[0] if isinstance(args, (list, tuple)) and args else str(args).split(" ", 1)[0]
        if Path(str(program).strip("\"'")).stem.lower() in _FORBIDDEN_PROGRAMS:
            raise AssertionError(f"a test tried to run the real queue: {program}")
        super().__init__(args, *rest, **kwargs)


def pytest_collection_modifyitems(config, items):
    """``integration`` tests need real pueue binaries; they run only when TREFOIL_PUEUE_DIR is set."""
    if os.environ.get("TREFOIL_PUEUE_DIR"):
        return
    skip = pytest.mark.skip(reason="integration: set TREFOIL_PUEUE_DIR to a folder with pueue and pueued")
    for item in items:
        if item.get_closest_marker("integration") is not None:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _offline_guard(monkeypatch, request):
    """No test may start pueue or open a connection to anything but this machine. An
    ``integration`` test may start the pueue it was given; the network stays closed to it too."""
    import socket

    if request.node.get_closest_marker("integration") is None:
        monkeypatch.setattr(subprocess, "Popen", _GuardedPopen)
    real_connect = socket.socket.connect

    def connect(self, address):
        host = address[0] if isinstance(address, tuple) else address
        if isinstance(host, str) and host not in _LOOPBACK and self.family in (socket.AF_INET, socket.AF_INET6):
            raise AssertionError(f"a test tried to reach the network: {address}")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)


def card_text(
    goal: str = "Do the thing",
    lane: str = "claude",
    resource_class: str = "light",
    done_when: str = "- file_exists: out.txt",
    extra: str = "",
    body: str = "",
) -> str:
    lines = ["---", f"goal: {goal}", f"lane: {lane}", f"resource_class: {resource_class}"]
    if extra:
        lines.append(textwrap.dedent(extra).strip("\n"))
    lines.append("done_when:")
    lines.extend("  " + line for line in textwrap.dedent(done_when).strip("\n").splitlines())
    lines.append("---")
    return "\n".join(lines) + "\n" + body


def make_card(**kwargs) -> TaskCard:
    return parse_card(card_text(**kwargs), source="test-card.md")


class ManualClock:
    """A clock tests move by hand."""

    def __init__(self, start: datetime | None = None):
        self.now = start or datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now += timedelta(**kwargs)


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    return project


def make_config(root: Path, **tables) -> Config:
    tables.setdefault("scheduler", {"poll_seconds": 0.02})
    return config_from_dict(tables, root)


@pytest.fixture
def config(root: Path) -> Config:
    return make_config(root)


@pytest.fixture
def queue(config: Config) -> JobQueue:
    return JobQueue(config.db_path)


def init_git(root: Path) -> None:
    """Create a git repository with one commit, using only local configuration."""
    run = lambda *args: subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)  # noqa: E731
    run("init", "-q")
    run("config", "user.email", "tests@example.invalid")
    run("config", "user.name", "Trefoil Tests")
    run("config", "commit.gpgsign", "false")
    (root / "README.md").write_text("fixture\n", encoding="utf-8")
    run("add", "-A")
    run("commit", "-q", "-m", "initial")


class Capture:
    """Stand-ins for stdout and stderr when calling the CLI in-process."""

    def __init__(self):
        self.out = io.StringIO()
        self.err = io.StringIO()
