"""``trefoil doctor``: what the machine and the installation look like right now."""

from __future__ import annotations

import platform
import shutil
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from trefoil import __version__, groupwatch
from trefoil.adapters.base import AgentAdapter
from trefoil.config import CONFIG_FILE, Config
from trefoil.executors.pueue import ExternalTask, GroupState
from trefoil.hardware.base import HardwareBackend, HardwareReading
from trefoil.jobqueue import JobQueue
from trefoil.scheduler import over_threshold
from trefoil.unreleased import Unreleased, started_without_release


@dataclass(frozen=True)
class CliStatus:
    lane: str
    adapter: str
    command: str
    path: str | None


@dataclass(frozen=True)
class GovernedQueue:
    """What doctor needs to look at an external queue the governor governs."""

    groups: Mapping[str, str]  # queue group -> lane
    tasks: Sequence[ExternalTask] = ()
    records: Sequence[Mapping[str, Any]] = ()  # decision-log rows
    error: str = ""
    notes: Sequence[str] = ()  # about the governor's config, such as the checks that note until the first seal (D74)
    group_states: Mapping[str, GroupState] = field(default_factory=dict)  # the queue's groups: paused, parallel
    groups_paused: Mapping[str, str] = field(default_factory=dict)  # [governor.groups_paused]
    now: datetime | None = None  # for "tasks started in the last hour"; None: that check is skipped
    config_error: str = ""  # [governor] cannot be read: the queue was not read either


@dataclass(frozen=True)
class DoctorReport:
    version: str
    python: str
    platform: str
    root: str
    config_file: str | None
    backend: str
    hardware: HardwareReading | None
    hardware_error: str
    over_threshold: tuple[str, ...]
    clis: tuple[CliStatus, ...]
    queue_counts: Mapping[str, int] = field(default_factory=dict)
    state_error: str = ""
    gpu_probe: str = ""  # the probe [hardware] gpu_probe resolved to
    gpu_probe_reason: str = ""  # why that probe was chosen
    memory_source: str = ""  # where RAM was read, when the backend says (psutil or /proc/meminfo)
    cpu_source: str = ""  # where CPU was read, when the backend says
    governed_groups: tuple[str, ...] = ()  # [governor.groups]; empty: the governor section is left out
    started_without_release: tuple[Unreleased, ...] = ()  # governed tasks the queue started past the governor
    governor_error: str = ""  # why the external queue could not be read
    governor_config_error: str = ""  # [governor] has configuration problems, so nothing of it was checked
    governed_counts: Mapping[str, int] = field(default_factory=dict)  # status -> tasks in the governed groups
    governor_notes: tuple[str, ...] = ()  # about the governor's config (D74)
    antigravity_lane: bool = False  # a lane already runs Antigravity (`agy` in its command)
    restart_hazards: tuple[groupwatch.Hazard, ...] = ()  # queued tasks above the lane cap behind a high parallel (#44)
    paused_groups: tuple[groupwatch.PausedGroup, ...] = ()  # governed groups the queue has paused
    paused_group_notes: tuple[str, ...] = ()  # paused "hold" groups where tasks started in the last hour (#47)

    def to_dict(self) -> dict[str, Any]:
        reading = self.hardware
        return {
            "version": self.version,
            "python": self.python,
            "platform": self.platform,
            "root": self.root,
            "config_file": self.config_file,
            "hardware": {
                "backend": self.backend,
                "gpu_probe": self.gpu_probe,
                "gpu_probe_reason": self.gpu_probe_reason,
                "memory_source": self.memory_source,
                "cpu_source": self.cpu_source,
                "error": self.hardware_error,
                "cpu_percent": reading.cpu_percent if reading else None,
                "cpu_avg_percent": reading.cpu_avg_percent if reading else None,
                "ram_used_mb": reading.ram_used_mb if reading else None,
                "ram_total_mb": reading.ram_total_mb if reading else None,
                "ram_free_mb": reading.ram_free_mb if reading else None,
                "disk_free_mb": reading.disk_free_mb if reading else None,
                "gpu_note": reading.gpu_note if reading else "",
                "gpus": [
                    {
                        "index": gpu.index,
                        "name": gpu.name,
                        "vram_used_mb": gpu.vram_used_mb,
                        "vram_total_mb": gpu.vram_total_mb,
                        "vram_free_mb": gpu.vram_free_mb,
                        "temperature_c": gpu.temperature_c,
                        "power_w": gpu.power_w,
                        "utilization_percent": gpu.utilization_percent,
                    }
                    for gpu in (reading.gpus if reading else ())
                ],
                "over_threshold": list(self.over_threshold),
            },
            "agent_clis": [
                {"lane": cli.lane, "adapter": cli.adapter, "command": cli.command, "path": cli.path, "found": cli.path is not None}
                for cli in self.clis
            ],
            "queue": dict(self.queue_counts),
            "state_error": self.state_error,
            "governor": {
                "groups": list(self.governed_groups),
                "started_without_release": [item.to_dict() for item in self.started_without_release],
                "error": self.governor_error,
                "config_error": self.governor_config_error,
                "external_queue": dict(self.governed_counts),
                "notes": list(self.governor_notes),
                "restart_hazards": [hazard.to_dict() for hazard in self.restart_hazards],
                "paused_groups": [item.to_dict() for item in self.paused_groups],
                "paused_group_notes": list(self.paused_group_notes),
            },
        }


def collect(config: Config, backend: HardwareBackend, adapters: Mapping[str, AgentAdapter], queue: JobQueue | None = None,
            governed: GovernedQueue | None = None) -> DoctorReport:
    """``governed``, when ``[governor.groups]`` is set: the governed groups, the external queue's
    tasks (or why they could not be read) and the decision-log rows, for the "started without
    release" check. Doctor only reads them."""
    reading: HardwareReading | None = None
    hardware_error = ""
    try:
        reading = backend.read()
    except Exception as exc:
        hardware_error = f"{type(exc).__name__}: {exc}"

    clis = []
    for name, lane in config.lanes.items():
        adapter = adapters.get(name)
        command = getattr(adapter, "command", ()) or (lane.adapter,)
        clis.append(CliStatus(lane=name, adapter=lane.adapter, command=command[0], path=adapter.find() if adapter else None))

    antigravity_lane = any(_runs_agy(lane.command or getattr(adapters.get(name), "command", ()) or (lane.adapter,))
                           for name, lane in config.lanes.items())
    if not antigravity_lane:
        clis.append(CliStatus("agy", "gemini", "agy", shutil.which("agy")))
    governed_counts: dict[str, int] = {}
    hazards: tuple[groupwatch.Hazard, ...] = ()
    paused: tuple[groupwatch.PausedGroup, ...] = ()
    paused_notes: tuple[str, ...] = ()
    if governed and not governed.error and not governed.config_error:
        for task in governed.tasks:
            if task.group in governed.groups:
                governed_counts[task.status] = governed_counts.get(task.status, 0) + 1
        states, settings = governed.group_states, governed.groups_paused
        hazards = groupwatch.restart_hazards(governed.tasks, states, governed.groups, config)
        paused = groupwatch.paused_groups(governed.tasks, states, governed.groups, settings)
        if governed.now is not None:
            paused_notes = groupwatch.started_in_paused(governed.tasks, states, governed.groups, settings, governed.now)
    counts: dict[str, int] = {}
    state_error = ""
    if queue is not None and config.db_path.exists():
        try:
            for job in queue.list():
                counts[job.state] = counts.get(job.state, 0) + 1
        except Exception as exc:
            state_error = f"{type(exc).__name__}: {exc}"

    return DoctorReport(
        version=__version__,
        python=sys.version.split()[0],
        platform=platform.platform(),
        root=str(config.root),
        config_file=str(config.source) if config.source else None,
        backend=getattr(backend, "name", type(backend).__name__),
        hardware=reading,
        hardware_error=hardware_error,
        over_threshold=tuple(over_threshold(reading, config)) if reading else (),
        clis=tuple(clis),
        queue_counts=counts,
        state_error=state_error,
        gpu_probe=config.hardware.gpu_probe,
        gpu_probe_reason=config.hardware.gpu_probe_reason,
        memory_source=str(getattr(backend, "memory_source", "") or ""),
        cpu_source=str(getattr(backend, "cpu_source", "") or ""),
        governed_groups=tuple(governed.groups) if governed else (),
        started_without_release=(started_without_release(governed.records, governed.tasks, governed.groups)
                                 if governed and not governed.error else ()),
        governor_error=governed.error if governed else "",
        governor_config_error=governed.config_error if governed else "",
        governed_counts=governed_counts,
        governor_notes=tuple(governed.notes) if governed else (),
        antigravity_lane=antigravity_lane,
        restart_hazards=hazards,
        paused_groups=paused,
        paused_group_notes=paused_notes,
    )


def _runs_agy(command: Sequence[str]) -> bool:
    """True when a lane command runs Antigravity: ``agy`` itself or through a wrapper such as ``wsl -e agy``."""
    for part in command:
        name = str(part).replace("\\", "/").rsplit("/", 1)[-1].lower()
        if name in ("agy", "agy.exe", "agy.cmd", "agy.bat"):  # a Windows install often wraps it in a .cmd
            return True
    return False


def render(report: DoctorReport) -> str:
    lines = [
        f"Trefoil {report.version} doctor",
        f"Project:  {report.root}",
        f"Config:   {report.config_file or f'no {CONFIG_FILE} found, using defaults'}",
        f"Python:   {report.python} on {report.platform}",
        "",
        f"Hardware (backend: {report.backend})",
    ]
    if report.gpu_probe:
        lines.append(f"  GPU probe: {report.gpu_probe} ({report.gpu_probe_reason or 'no reason recorded'})")
    for what, source in (("RAM", report.memory_source), ("CPU", report.cpu_source)):
        if source and source != "psutil":
            lines.append(f"  {what} read from {source}")
    reading = report.hardware
    if reading is None:
        lines.append(f"  could not read hardware: {report.hardware_error}")
    else:
        average = f" (average {reading.cpu_avg_percent:.0f}%)" if reading.cpu_avg_percent is not None else ""
        lines.append(f"  CPU: {reading.cpu_percent:.0f}%{average}")
        lines.append(
            f"  RAM: {reading.ram_used_mb / 1024:.1f} / {reading.ram_total_mb / 1024:.1f} GB ({reading.ram_percent:.0f}%), "
            f"{reading.ram_free_mb / 1024:.1f} GB free"
        )
        if reading.disk_free_mb is not None:
            lines.append(f"  Disk: {reading.disk_free_mb / 1024:.1f} GB free")
        if not reading.gpus:
            lines.append(f"  GPU: none detected ({reading.gpu_note or 'no details'})")
        for gpu in reading.gpus:
            temperature = f"{gpu.temperature_c:.0f} C" if gpu.temperature_c is not None else "temperature n/a"
            power = f"{gpu.power_w:.0f} W" if gpu.power_w is not None else "power n/a"
            busy = f"  {gpu.utilization_percent:.0f}% busy" if gpu.utilization_percent is not None else ""
            lines.append(
                f"  GPU {gpu.index}: {gpu.name}  VRAM {gpu.vram_used_mb / 1024:.1f} / "
                f"{gpu.vram_total_mb / 1024:.1f} GB ({gpu.vram_percent:.0f}%)  {temperature}  {power}{busy}"
            )
        for item in report.over_threshold:
            lines.append(f"  WARNING: {item}")
    lines += ["", "Agent CLIs"]
    width = max((len(cli.lane) for cli in report.clis), default=4)
    for cli in report.clis:
        if cli.path:
            lines.append(f"  {cli.lane:<{width}}  found      {cli.path}")
        else:
            lines.append(f"  {cli.lane:<{width}}  not found  (looked for {cli.command!r} on PATH)")
    if report.governed_groups:
        lines += ["", f"Governor (governed groups: {', '.join(report.governed_groups)})"]
        if report.governor_config_error:
            lines.append(f"  not checked: {report.governor_config_error}")
        elif report.governor_error:
            lines.append(f"  could not read the external queue: {report.governor_error}")
        elif report.started_without_release:
            lines.append("  WARNING: started without release (add into governed groups with `pueue add --stashed`):")
            lines.extend(f"    - {item.describe()}" for item in report.started_without_release)
        else:
            lines.append("  started without release: none")
        if not report.governor_error and not report.governor_config_error:
            for hazard in report.restart_hazards:
                lines.append(f"  WARNING: {hazard.describe()}")
                lines.append(f"    fix: {hazard.fix()}")
            if not report.restart_hazards:
                lines.append("  restart hazard: none")
        lines.extend(f"  {item.describe()}" for item in report.paused_groups)
        lines.extend(f"  note: {note}" for note in report.paused_group_notes)
        if report.governed_counts:
            summary = ", ".join(f"{count} {state}" for state, count in sorted(report.governed_counts.items()))
            lines.append(f"  external queue, governed groups: {summary}")
        elif not report.governor_error and not report.governor_config_error:
            lines.append("  external queue, governed groups: no tasks")
        lines.extend(f"  note: {note}" for note in report.governor_notes)
    if not report.antigravity_lane:
        lines.extend(["", "Optional Antigravity lane (unverified flags, check your installed CLI)",
                      "[lanes.agy]", 'adapter = "gemini"', 'command = ["agy"]'])
    lines.append("")
    # Trefoil's own job queue (`trefoil run`). With a governor, say so: the external queue is counted above.
    label = "Own jobs:" if report.governed_groups else "Queue:   "
    if report.state_error:
        lines.append(f"State:    could not read the queue: {report.state_error}")
    elif report.queue_counts:
        summary = ", ".join(f"{count} {state}" for state, count in sorted(report.queue_counts.items()))
        lines.append(f"{label} {summary}")
    else:
        lines.append(f"{label} empty" + (" (Trefoil's own queue, `trefoil run`)" if report.governed_groups else ""))
    return "\n".join(lines)
