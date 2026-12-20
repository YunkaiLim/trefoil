"""The agent adapter seam: how Trefoil hands one prompt to one agent and gets the outcome back."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class RunRequest:
    prompt: str
    cwd: Path
    job_dir: Path  # stdout.txt and stderr.txt are written here
    timeout_s: float | None = None
    max_turns: int | None = None
    model: str = ""
    canary: bool = False
    cancel: threading.Event | None = None  # set by the worker when it is asked to stop


@dataclass(frozen=True)
class RunResult:
    exit_code: int | None
    final_text: str = ""
    duration_s: float = 0.0
    timed_out: bool = False
    cancelled: bool = False
    error: str = ""
    model: str = ""
    tokens_used: int | None = None
    diagnostics: str = ""

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.cancelled and not self.error


# Called with the pid of the process the adapter spawned, as soon as it exists.
SpawnCallback = Callable[[int], None]


class AgentAdapter(Protocol):
    name: str

    def find(self) -> str | None:
        """Path of the agent's official CLI, or ``None`` when it is not installed."""

    def run(self, request: RunRequest, on_spawn: SpawnCallback | None = None) -> RunResult: ...

    def read_usage(self) -> float | None:
        """Fraction (0..1) of the current quota window already used, when the
        official CLI exposes it; otherwise ``None``."""
