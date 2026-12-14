"""``trefoil doctor``: what the machine and the installation look like right now."""

from __future__ import annotations

import platform
import shutil
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from trefoil import __version__
from trefoil.adapters.base import AgentAdapter
from trefoil.config import CONFIG_FILE, Config
from trefoil.hardware.base import HardwareBackend, HardwareReading
from trefoil.jobqueue import JobQueue
from trefoil.scheduler import over_threshold


@dataclass(frozen=True)
class CliStatus:
    lane: str
    adapter: str
    command: str
    path: str | None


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
        }


def collect(config: Config, backend: HardwareBackend, adapters: Mapping[str, AgentAdapter], queue: JobQueue | None = None) -> DoctorReport:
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

    if not any(cli.command == "agy" for cli in clis):
        clis.append(CliStatus("agy", "gemini", "agy", shutil.which("agy")))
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
    )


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
    lines.extend(["", "Optional Antigravity lane (unverified flags, check your installed CLI)",
                  "[lanes.agy]", 'adapter = "gemini"', 'command = ["agy"]', ""])
    if report.state_error:
        lines.append(f"State:    could not read the queue: {report.state_error}")
    elif report.queue_counts:
        summary = ", ".join(f"{count} {state}" for state, count in sorted(report.queue_counts.items()))
        lines.append(f"Queue:    {summary}")
    else:
        lines.append("Queue:    empty")
    return "\n".join(lines)
