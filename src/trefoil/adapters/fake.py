"""A fake agent for tests and dry runs. It never starts a process."""

from __future__ import annotations

import time
from collections.abc import Callable

from trefoil.adapters.base import RunRequest, RunResult, SpawnCallback

Behavior = Callable[[RunRequest], "RunResult | str | None"]


class FakeAdapter:
    """Runs a Python callable in place of an agent.

    The callable may do the "work" (write files under ``request.cwd``) and return
    the agent's final text, a full ``RunResult``, or nothing.
    """

    def __init__(self, name: str = "fake", behavior: Behavior | None = None, installed: bool = True, usage: float | None = None):
        self.name = name
        self.behavior = behavior
        self.installed = installed
        self.usage = usage
        self.requests: list[RunRequest] = []

    def find(self) -> str | None:
        return f"<fake {self.name}>" if self.installed else None

    def read_usage(self) -> float | None:
        return self.usage

    def run(self, request: RunRequest, on_spawn: SpawnCallback | None = None) -> RunResult:
        self.requests.append(request)
        if not self.installed:
            return RunResult(exit_code=None, error=f"{self.name} CLI not found on PATH")
        started = time.monotonic()
        outcome = self.behavior(request) if self.behavior else None
        duration = time.monotonic() - started
        if isinstance(outcome, RunResult):
            return outcome
        return RunResult(exit_code=0, final_text=outcome or "", duration_s=duration)
