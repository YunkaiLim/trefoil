"""Linux readings straight from ``/proc``, for when psutil is missing or fails.

``/proc/meminfo`` gives RAM and ``/proc/stat`` gives CPU time. Both are plain text
that the kernel has kept stable for many years; the parsers take the text so tests
can feed recorded samples.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path

MEMINFO = Path("/proc/meminfo")
PROC_STAT = Path("/proc/stat")


def parse_meminfo(text: str) -> tuple[float, float]:
    """``(total_mb, available_mb)`` from ``/proc/meminfo``.

    ``MemAvailable`` (kernel 3.14 and later) is the kernel's own estimate of what a new
    program can use. Older kernels lack it; then free + buffers + page cache stands in,
    which overstates a little. Raises ``ValueError`` without ``MemTotal``.
    """
    values: dict[str, float] = {}
    for line in text.splitlines():
        key, sep, rest = line.partition(":")
        if not sep:
            continue
        parts = rest.split()
        if not parts:
            continue
        try:
            amount = float(parts[0])
        except ValueError:
            continue
        values[key.strip()] = amount / 1024  # the memory lines are in kB (KiB); the others are not read
    if "MemTotal" not in values:
        raise ValueError("no MemTotal line in /proc/meminfo")
    total = values["MemTotal"]
    if "MemAvailable" in values:
        available = values["MemAvailable"]
    else:
        available = sum(values.get(key, 0.0) for key in ("MemFree", "Buffers", "Cached"))
    return total, min(max(available, 0.0), total)


def read_meminfo(path: Path = MEMINFO) -> tuple[float, float]:
    return parse_meminfo(path.read_text(encoding="ascii", errors="replace"))


def parse_proc_stat(text: str) -> tuple[float, float]:
    """``(busy, total)`` CPU time in clock ticks from the first ``cpu`` line of ``/proc/stat``.

    Idle time is ``idle + iowait``. ``guest`` and ``guest_nice`` are already counted in
    ``user`` and ``nice``, so they are left out of the total, as psutil and top do.
    """
    for line in text.splitlines():
        parts = line.split()
        if parts and parts[0] == "cpu":
            numbers = [float(item) for item in parts[1:]]
            if len(numbers) < 4:
                break
            fields = numbers[:8]  # user nice system idle iowait irq softirq steal
            idle = fields[3] + (fields[4] if len(fields) > 4 else 0.0)
            total = sum(fields)
            return total - idle, total
    raise ValueError("no aggregate cpu line in /proc/stat")


class ProcStatCpu:
    """A stand-in for ``psutil.cpu_percent(interval)`` that reads ``/proc/stat``.

    With an interval it reads twice, that many seconds apart. Without one it compares
    with its previous call; the very first such call has nothing to compare with and
    returns 0.0, as psutil does (``CpuAverager`` discards that warm-up).
    """

    def __init__(
        self,
        read_text: Callable[[], str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._read_text = read_text or (lambda: PROC_STAT.read_text(encoding="ascii", errors="replace"))
        self._sleep = sleep
        self._last: tuple[float, float] | None = None
        self._lock = threading.Lock()

    def __call__(self, interval: float | None = None) -> float:
        with self._lock:
            if interval:
                start = parse_proc_stat(self._read_text())
                self._sleep(interval)
            else:
                start = self._last
            now = parse_proc_stat(self._read_text())
            self._last = now
        if start is None:
            return 0.0
        busy, total = now[0] - start[0], now[1] - start[1]
        if total <= 0:
            return 0.0
        return max(0.0, min(100.0, 100.0 * busy / total))
