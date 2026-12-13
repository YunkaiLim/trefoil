"""The ``[crystallizer]`` table of ``trefoil.toml``."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Any

from trefoil.config import ConfigError
from trefoil.crystallizer.mining import MiningSettings

# Where the vendor CLIs keep their session logs. Read only when the user runs `trefoil crystallize mine`.
DEFAULT_TRANSCRIPTS = ("~/.claude/projects", "~/.codex/sessions")


@dataclass(frozen=True)
class CrystallizerSettings:
    transcripts: tuple[str, ...] = DEFAULT_TRANSCRIPTS
    min_sessions: int = 2
    min_occurrences: int = 3
    min_steps: int = 2
    max_steps: int = 6
    auto_enable_read_only: bool = True
    unused_days: int = 30
    superseded_min_sessions: int = 5
    mcp_max_tools: int = 8
    step_timeout_seconds: int = 300

    @property
    def mining(self) -> MiningSettings:
        return MiningSettings(self.min_sessions, self.min_occurrences, self.min_steps, self.max_steps)

    @classmethod
    def from_table(cls, table: Mapping[str, Any]) -> CrystallizerSettings:
        known = {item.name: item for item in fields(cls)}
        problems = [f"[crystallizer] unknown key '{key}'" for key in table if key not in known]
        values: dict[str, Any] = {}
        for key, value in table.items():
            if key not in known:
                continue
            if key == "transcripts":
                if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
                    problems.append("[crystallizer] transcripts must be a list of paths")
                else:
                    values[key] = tuple(value)
            elif key == "auto_enable_read_only":
                if not isinstance(value, bool):
                    problems.append("[crystallizer] auto_enable_read_only must be true or false")
                else:
                    values[key] = value
            elif isinstance(value, bool) or not isinstance(value, int) or value < 1:
                problems.append(f"[crystallizer] {key} must be a whole number of at least 1")
            else:
                values[key] = value
        settings = cls(**values) if not problems else cls()
        if not problems and settings.min_steps < 2:
            problems.append("[crystallizer] min_steps must be at least 2: one command is not a sequence")
        if not problems and settings.max_steps < settings.min_steps:
            problems.append("[crystallizer] max_steps must not be smaller than min_steps")
        if problems:
            raise ConfigError(problems)
        return settings
