"""Agent adapters: one per official vendor CLI, plus a fake."""

from __future__ import annotations

from trefoil.adapters.base import AgentAdapter, RunRequest, RunResult
from trefoil.adapters.cli import ClaudeAdapter, CliAdapter, CodexAdapter, GeminiAdapter
from trefoil.adapters.fake import FakeAdapter
from trefoil.config import Config

_KINDS = {"claude": ClaudeAdapter, "codex": CodexAdapter, "gemini": GeminiAdapter}


def build_adapters(config: Config) -> dict[str, AgentAdapter]:
    """One adapter per configured lane, keyed by lane name."""
    adapters: dict[str, AgentAdapter] = {}
    for name, lane in config.lanes.items():
        if lane.adapter == "fake":
            adapters[name] = FakeAdapter(name=name)
        else:
            adapters[name] = _KINDS[lane.adapter](
                command=lane.command, extra_args=lane.extra_args,
                permission_mode=lane.permission_mode, sandbox=lane.sandbox,
            )
    return adapters


__all__ = [
    "AgentAdapter",
    "ClaudeAdapter",
    "CliAdapter",
    "CodexAdapter",
    "FakeAdapter",
    "GeminiAdapter",
    "RunRequest",
    "RunResult",
    "build_adapters",
]
