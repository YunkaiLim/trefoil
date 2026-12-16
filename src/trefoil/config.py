"""Loads ``trefoil.toml`` into frozen dataclasses. Every setting has a default."""

from __future__ import annotations

import math
import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from trefoil.hardware.select import GPU_PROBES, choose_gpu_probe
from trefoil.scale import LaneScale, parse_scale

CONFIG_FILE = "trefoil.toml"
STATE_DIR = ".trefoil"

RESOURCE_CLASSES = ("gpu-heavy", "browser", "cpu-heavy", "light")
DEFAULT_LIMITS = {"gpu-heavy": 1, "browser": 1, "cpu-heavy": 1, "light": 4}
ADAPTER_KINDS = ("claude", "codex", "gemini", "fake")
BUILTIN_LANES = ("claude", "codex", "gemini")
EXHAUSTION = ("RESOURCE_EXHAUSTED", "429", "rate limit", "usage limit")
DEFAULT_ROLE = "unassigned"


class ConfigError(ValueError):
    """Raised with every problem found in the configuration file."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class Thresholds:
    """Admission stops past these. A value of 0 switches that check off.

    The percent thresholds compare shares of the total. The absolute ones (D34)
    compare megabytes and an averaged CPU reading, for machines where a share says
    little, such as a graphics card that idles at 90 % VRAM."""

    gpu_vram_percent: float = 90.0
    gpu_temperature_c: float = 85.0
    gpu_power_w: float = 0.0
    cpu_percent: float = 90.0
    ram_percent: float = 90.0
    ram_free_mb_min: float = 0.0  # hold every job while free RAM is below this
    gpu_vram_used_mb_max: float = 0.0  # hold GPU-wanting jobs while used VRAM is above this
    cpu_avg_percent_max: float = 0.0  # hold every job while the averaged CPU is above this
    disk_free_mb_min: float = 0.0  # hold every job while free disk space is below this


@dataclass(frozen=True)
class HardwareSettings:
    """How the system backend reads the machine: the plain keys of ``[hardware]``."""

    gpu_probe: str = "nvml"  # the probe that reads: nvml | nvidia-smi | rocm-smi | none ("auto" is resolved at load)
    cpu_samples: int = 3  # CPU readings averaged for cpu_avg_percent_max
    disk_path: str = ""  # where free disk space is read; empty means the project root
    gpu_probe_setting: str = ""  # what [hardware] gpu_probe says ("auto", a probe name), "" when not set
    gpu_probe_reason: str = "the default; [hardware] gpu_probe is not set"  # why gpu_probe was chosen


@dataclass(frozen=True)
class Estimate:
    """What starting one job of a resource class is assumed to add."""

    gpu_vram_mb: float = 0.0
    ram_mb: float = 0.0


@dataclass(frozen=True)
class QuotaWindow:
    window_minutes: float
    anchor: datetime
    budget_minutes: float
    default_job_minutes: float = 15.0
    backfill_minutes: float = 30.0


@dataclass(frozen=True)
class Account:
    max_parallel: int | None = None
    quota: QuotaWindow | None = None


@dataclass(frozen=True)
class Lane:
    name: str
    adapter: str
    role: str = DEFAULT_ROLE
    model: str = ""
    command: tuple[str, ...] = ()
    quota: QuotaWindow | None = None
    permission_mode: str = ""
    sandbox: str = ""
    extra_args: tuple[str, ...] = ()
    exhaustion_patterns: tuple[str, ...] = EXHAUSTION
    cooldown_minutes: float | None = None
    max_parallel: int | None = None
    enabled: bool = True
    requires_approval: bool = False
    account: str = ""
    cost_weight: float = 1.0
    requeue_on_quota: bool = False
    fallback_lanes: tuple[str, ...] = ()
    scale: LaneScale | None = None  # [lanes.X.scale]: caps that follow free memory (trefoil.scale)
    gpu_lock: str = ""  # the file a task of this lane keeps while it uses the GPU (governor mode, GOVERNOR.md 3.1)


@dataclass(frozen=True)
class Config:
    root: Path
    limits: Mapping[str, int] = field(default_factory=lambda: MappingProxyType(dict(DEFAULT_LIMITS)))
    thresholds: Thresholds = Thresholds()
    hardware: HardwareSettings = HardwareSettings()
    estimates: Mapping[str, Estimate] = field(default_factory=lambda: MappingProxyType({}))
    accounts: Mapping[str, Account] = field(default_factory=lambda: MappingProxyType({}))
    lanes: Mapping[str, Lane] = field(default_factory=lambda: MappingProxyType({}))
    max_attempts: int = 2
    poll_seconds: float = 2.0
    source: Path | None = None

    @property
    def state_dir(self) -> Path:
        return self.root / STATE_DIR

    @property
    def db_path(self) -> Path:
        return self.state_dir / "state.sqlite"

    @property
    def disk_path(self) -> Path:
        """Where free disk space is read: ``[hardware] disk_path`` (relative to the root), else the root."""
        return self.root / self.hardware.disk_path if self.hardware.disk_path else self.root

    def job_dir(self, job_id: str) -> Path:
        return self.state_dir / "jobs" / job_id

    def lane(self, name: str) -> Lane | None:
        return self.lanes.get(name)

    def estimate(self, resource_class: str) -> Estimate:
        return self.estimates.get(resource_class, Estimate(gpu_vram_mb=1024 if resource_class == "gpu-heavy" else 0))


def find_root(start: Path | None = None, explicit: str | os.PathLike[str] | None = None) -> Path:
    """The project root: explicit path, else ``TREFOIL_PROJECT``, else the nearest
    parent holding ``trefoil.toml``, else the starting directory."""
    if explicit:
        return Path(explicit).resolve()
    env = os.environ.get("TREFOIL_PROJECT")
    if env:
        return Path(env).resolve()
    here = (start or Path.cwd()).resolve()
    for candidate in (here, *here.parents):
        if (candidate / CONFIG_FILE).is_file():
            return candidate
    return here


def load_config(root: Path) -> Config:
    """Read ``<root>/trefoil.toml``. A missing file yields the defaults."""
    root = Path(root).resolve()
    path = root / CONFIG_FILE
    if not path.is_file():
        return config_from_dict({}, root)
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (tomllib.TOMLDecodeError, UnicodeError, OSError) as exc:
        raise ConfigError([f"{path}: {exc}"]) from exc
    return config_from_dict(data, root, source=path)


def config_from_dict(data: Mapping[str, Any], root: Path, source: Path | None = None) -> Config:
    problems: list[str] = []
    known_top = {"limits", "hardware", "lanes", "scheduler", "accounts"}
    for key in data:
        if key not in known_top and not _is_extension_table(key):
            problems.append(f"unknown section [{key}]")

    limits = dict(DEFAULT_LIMITS)
    for name, value in _table(data, "limits", problems).items():
        if name not in RESOURCE_CLASSES:
            problems.append(f"[limits] unknown resource class {name!r}")
        elif not _is_int(value) or value < 0:
            problems.append(f"[limits] {name} must be a whole number of 0 or more")
        else:
            limits[name] = value

    hardware = _table(data, "hardware", problems)
    for key in hardware:
        if key not in {"thresholds", "estimates", "gpu_probe", "cpu_samples", "disk_path"}:
            problems.append(f"[hardware] unknown key {key!r}")
    thresholds = _dataclass_from(Thresholds, _table(hardware, "thresholds", problems), "[hardware.thresholds]", problems)
    for key in ("cpu_percent", "cpu_avg_percent_max"):
        if getattr(thresholds, key) > 100:
            problems.append(f"[hardware.thresholds] {key} must be between 0 and 100")
    settings = _hardware_settings(hardware, problems)
    estimates: dict[str, Estimate] = {}
    for name, raw in _table(hardware, "estimates", problems).items():
        if name not in RESOURCE_CLASSES:
            problems.append(f"[hardware.estimates] unknown resource class {name!r}")
        elif not isinstance(raw, Mapping):
            problems.append(f"[hardware.estimates.{name}] must be a table")
        else:
            if name == "gpu-heavy":
                raw = {"gpu_vram_mb": 1024, **raw}
            estimates[name] = _dataclass_from(Estimate, raw, f"[hardware.estimates.{name}]", problems)

    lanes: dict[str, Lane] = {name: Lane(name=name, adapter=name) for name in BUILTIN_LANES}
    for name, raw in _table(data, "lanes", problems).items():
        if not isinstance(raw, Mapping):
            problems.append(f"[lanes.{name}] must be a table")
            continue
        lane = _lane_from(name, raw, problems)
        if lane is not None:
            lanes[name] = lane

    for lane in lanes.values():
        for fallback in lane.fallback_lanes:
            if fallback not in lanes or fallback == lane.name:
                problems.append(f"[lanes.{lane.name}] fallback_lanes must name other known lanes, got {fallback!r}")

    accounts = {}
    for name, raw in _table(data, "accounts", problems).items():
        where = f"[accounts.{name}]"
        if not isinstance(raw, Mapping):
            problems.append(f"{where} must be a table")
            continue
        cap = raw.get("max_parallel")
        if cap is not None and (not _is_int(cap) or cap < 1):
            problems.append(f"{where} max_parallel must be a positive integer")
        for key in set(raw) - {"max_parallel", "window_minutes", "anchor", "budget_minutes"}:
            problems.append(f"{where} unknown key {key!r}")
        quota = None
        if "budget_minutes" in raw:
            windows = {(lane.quota.window_minutes, lane.quota.anchor) for lane in lanes.values()
                       if lane.account == name and lane.quota}
            if len(windows) > 1 and not {"window_minutes", "anchor"} <= raw.keys():
                problems.append(f"{where} specify window_minutes and anchor for different lane windows")
            length, anchor = next(iter(windows), (300, "1970-01-01T00:00:00+00:00"))
            quota = _quota_from({"window_minutes": raw.get("window_minutes", length),
                                 "anchor": raw.get("anchor", anchor), "budget_minutes": raw["budget_minutes"]},
                                where, problems)
        accounts[name] = Account(cap, quota)
    for lane in lanes.values():
        if lane.account and lane.account not in accounts:
            problems.append(f"[lanes.{lane.name}] unknown account {lane.account!r}")

    scheduler = _table(data, "scheduler", problems)
    max_attempts = scheduler.get("max_attempts", 2)
    poll_seconds = scheduler.get("poll_seconds", 2.0)
    for key in scheduler:
        if key not in {"max_attempts", "poll_seconds"}:
            problems.append(f"[scheduler] unknown key {key!r}")
    if not _is_int(max_attempts) or max_attempts < 1:
        problems.append("[scheduler] max_attempts must be a whole number of 1 or more")
        max_attempts = 2
    if not _is_number(poll_seconds) or poll_seconds <= 0:
        problems.append("[scheduler] poll_seconds must be a positive number")
        poll_seconds = 2.0

    if problems:
        raise ConfigError(problems)
    return Config(
        root=Path(root).resolve(),
        limits=MappingProxyType(limits),
        thresholds=thresholds,
        hardware=settings,
        estimates=MappingProxyType(estimates),
        lanes=MappingProxyType(lanes),
        accounts=MappingProxyType(accounts),
        max_attempts=max_attempts,
        poll_seconds=float(poll_seconds),
        source=source,
    )


# Sections owned by later milestones are validated by their own modules, which
# read them with ``load_extension_table``.
_EXTENSION_TABLES = {
    "hygiene", "map", "crystallizer", "canary",
    "governor", "resources", "effort", "guards", "seats", "policy", "routing", "report", "methods", "skills", "quick",
    "power",
    "reclaim", "channel", "scoring", "feedback", "entropy",  # the v1.2 owner requirements (CREW.md)
    "arena",
}


def _is_extension_table(key: str) -> bool:
    return key in _EXTENSION_TABLES


def load_extension_table(root: Path, name: str) -> Mapping[str, Any]:
    """Return a raw top-level table (for example ``[hygiene]``) or an empty mapping."""
    path = Path(root) / CONFIG_FILE
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (tomllib.TOMLDecodeError, UnicodeError, OSError) as exc:
        raise ConfigError([f"{path}: {exc}"]) from exc
    table = data.get(name, {})
    if not isinstance(table, Mapping):
        raise ConfigError([f"[{name}] must be a table"])
    return table


def _hardware_settings(hardware: Mapping[str, Any], problems: list[str]) -> HardwareSettings:
    probe = hardware.get("gpu_probe")
    samples = hardware.get("cpu_samples", 3)
    disk_path = hardware.get("disk_path", "")
    if probe is not None and probe not in GPU_PROBES:
        problems.append(f"[hardware] gpu_probe must be one of {', '.join(GPU_PROBES)} (got {probe!r})")
        probe = None
    choice = choose_gpu_probe(probe)  # "auto" becomes a concrete probe here, with its reason
    if not _is_int(samples) or samples < 1:
        problems.append("[hardware] cpu_samples must be a whole number of 1 or more")
        samples = 3
    if not isinstance(disk_path, str):
        problems.append("[hardware] disk_path must be a path")
        disk_path = ""
    return HardwareSettings(
        gpu_probe=choice.name,
        cpu_samples=samples,
        disk_path=disk_path.strip(),
        gpu_probe_setting=choice.setting,
        gpu_probe_reason=choice.reason,
    )


def _lane_from(name: str, raw: Mapping[str, Any], problems: list[str]) -> Lane | None:
    where = f"[lanes.{name}]"
    before = len(problems)
    for key in raw:
        if key not in {"adapter", "role", "model", "command", "quota", "permission_mode", "sandbox", "extra_args", "exhaustion_patterns", "cooldown_minutes",
                        "max_parallel", "enabled", "requires_approval", "account", "cost_weight",
                        "requeue_on_quota", "fallback_lanes", "scale", "gpu_lock"}:
            problems.append(f"{where} unknown key {key!r}")
    adapter = raw.get("adapter", name if name in BUILTIN_LANES else None)
    if adapter not in ADAPTER_KINDS:
        problems.append(f"{where} adapter must be one of {', '.join(ADAPTER_KINDS)}")
    role = raw.get("role", DEFAULT_ROLE)
    model = raw.get("model", "")
    command = raw.get("command", [])
    if not isinstance(role, str) or not role.strip():
        problems.append(f"{where} role must be a non-empty string")
    if not isinstance(model, str):
        problems.append(f"{where} model must be a string")
    if not isinstance(command, list) or not all(isinstance(part, str) and part for part in command):
        problems.append(f"{where} command must be a list of non-empty strings")
    cap = raw.get("max_parallel")
    if cap is not None and (not _is_int(cap) or cap < 1):
        problems.append(f"{where} max_parallel must be a positive integer")
    for key in ("enabled", "requires_approval", "requeue_on_quota"):
        if key in raw and not isinstance(raw[key], bool):
            problems.append(f"{where} {key} must be true or false")
    fallbacks = raw.get("fallback_lanes", [])
    if not isinstance(fallbacks, list) or not all(isinstance(x, str) and x.strip() for x in fallbacks):
        problems.append(f"{where} fallback_lanes must be a list of lane names")
    account, weight = raw.get("account", ""), raw.get("cost_weight", 1.0)
    if not isinstance(account, str):
        problems.append(f"{where} account must be a string")
    if not _is_number(weight) or not math.isfinite(weight) or weight <= 0:
        problems.append(f"{where} cost_weight must be positive")
    patterns = raw.get("exhaustion_patterns", list(EXHAUSTION))
    if not isinstance(patterns, list) or not all(isinstance(p, str) and p.strip() for p in patterns):
        problems.append(f"{where} exhaustion_patterns must be a list of non-empty strings")
    cooldown = raw.get("cooldown_minutes")
    if cooldown is not None and (not _is_number(cooldown) or not math.isfinite(cooldown) or cooldown <= 0):
        problems.append(f"{where} cooldown_minutes must be positive")
    extra = raw.get("extra_args", [])
    if not isinstance(extra, list) or not all(isinstance(a, str) and a for a in extra):
        problems.append(f"{where} extra_args must be a list of non-empty strings")
    for key, vendor in (("permission_mode", "claude"), ("sandbox", "codex")):
        if key in raw and (adapter != vendor or not isinstance(raw[key], str) or not raw[key].strip()):
            problems.append(f"{where} {key} must be a non-empty string for {vendor}")
    if len(problems) == before:
        for arg in [*command, *extra]:
            if arg.split("=")[0] in ("--model", "-m", "--max-turns"):
                problems.append(f"{where} set model on the lane and max_turns on the card instead of {arg}")
    gpu_lock = raw.get("gpu_lock", "")
    if not isinstance(gpu_lock, str) or ("gpu_lock" in raw and not gpu_lock.strip()):
        problems.append(f"{where} gpu_lock must be a path")
        gpu_lock = ""
    quota = None
    if "quota" in raw:
        quota = _quota_from(raw["quota"], f"[lanes.{name}.quota]", problems)
    scale = None
    if "scale" in raw:
        scale = parse_scale(raw["scale"], f"[lanes.{name}.scale]", cap if _is_int(cap) and cap >= 1 else None, problems)
    if len(problems) > before:
        return None
    return Lane(name=name, adapter=adapter, role=role.strip(), model=model, command=tuple(command), quota=quota,
                permission_mode=raw.get("permission_mode", ""), sandbox=raw.get("sandbox", ""),
                extra_args=tuple(extra), exhaustion_patterns=tuple(patterns), cooldown_minutes=cooldown,
                requeue_on_quota=raw.get("requeue_on_quota", False), fallback_lanes=tuple(fallbacks),
                account=account, cost_weight=weight, max_parallel=cap, enabled=raw.get("enabled", True), requires_approval=raw.get("requires_approval", False),
                scale=scale, gpu_lock=gpu_lock.strip())


def _quota_from(raw: Any, where: str, problems: list[str]) -> QuotaWindow | None:
    if not isinstance(raw, Mapping):
        problems.append(f"{where} must be a table")
        return None
    before = len(problems)
    allowed = {"window_minutes", "anchor", "budget_minutes", "default_job_minutes", "backfill_minutes"}
    for key in raw:
        if key not in allowed:
            problems.append(f"{where} unknown key {key!r}")
    for key in ("window_minutes", "anchor", "budget_minutes"):
        if key not in raw:
            problems.append(f"{where} {key} is required")
    numbers: dict[str, float] = {}
    for key, default in (("window_minutes", None), ("budget_minutes", None), ("default_job_minutes", 15.0), ("backfill_minutes", 30.0)):
        value = raw.get(key, default)
        if value is None:
            continue
        if not _is_number(value) or not math.isfinite(value) or value < 0 or (key == "window_minutes" and value <= 0):
            problems.append(f"{where} {key} must be a positive number")
        else:
            numbers[key] = float(value)
    anchor = raw.get("anchor")
    if anchor is not None:
        anchor = _aware_datetime(anchor)
        if anchor is None:
            problems.append(f"{where} anchor must be a date-time with a UTC offset, e.g. 2026-01-05T00:00:00+08:00")
    if len(problems) > before:
        return None
    return QuotaWindow(anchor=anchor, **numbers)


def _aware_datetime(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value
    return None


def _table(data: Mapping[str, Any], key: str, problems: list[str]) -> Mapping[str, Any]:
    value = data.get(key, {})
    if not isinstance(value, Mapping):
        problems.append(f"[{key}] must be a table")
        return {}
    return value


def _dataclass_from(cls: type, raw: Mapping[str, Any], where: str, problems: list[str]):
    fields = cls.__dataclass_fields__
    values: dict[str, float] = {}
    for key, value in raw.items():
        if key not in fields:
            problems.append(f"{where} unknown key {key!r}")
        elif not _is_number(value) or not math.isfinite(value) or value < 0:
            problems.append(f"{where} {key} must be a number of 0 or more")
        else:
            values[key] = float(value)
    return cls(**values)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)
