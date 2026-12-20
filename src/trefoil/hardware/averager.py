"""CPU readings averaged over the last few samples (D34: one short sample is noise)."""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable


class CpuAverager:
    """Keeps the last ``window`` CPU samples and averages them.

    ``sample()`` asks psutil without blocking, which measures the CPU since the
    previous call, so readings taken every few seconds average the whole gap.
    psutil's first non-blocking call in a thread has nothing to compare against and
    returns a meaningless 0.0, so the first sample in each thread blocks for
    ``interval`` seconds instead. With ``interval`` 0 that first call is only a
    warm-up and is not counted. A sample asked for less than ``interval`` seconds
    after the previous one is not taken; the previous one still stands.

    ``sample_cpu`` has the signature of ``psutil.cpu_percent(interval)``; tests pass a fake.
    """

    def __init__(
        self,
        window: int = 3,
        interval: float = 0.2,
        sample_cpu: Callable[[float | None], float] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        if not isinstance(window, int) or isinstance(window, bool) or window < 1:
            raise ValueError("window must be a whole number of 1 or more")
        if interval < 0:
            raise ValueError("interval must be 0 or more seconds")
        self.window = window
        self.interval = float(interval)
        self._samples: deque[float] = deque(maxlen=window)
        self._sample_cpu = sample_cpu or _psutil_cpu_percent
        self._clock = clock
        self._warm_threads: set[int] = set()
        self._last_at: float | None = None
        self._lock = threading.Lock()

    @property
    def samples(self) -> tuple[float, ...]:
        return tuple(self._samples)

    @property
    def latest(self) -> float | None:
        return self._samples[-1] if self._samples else None

    @property
    def average(self) -> float | None:
        return sum(self._samples) / len(self._samples) if self._samples else None

    def add(self, percent: float) -> None:
        """Record a sample taken elsewhere."""
        self._samples.append(float(percent))

    def sample(self) -> float:
        """Take one sample, unless the previous one is too recent, and return the latest reading."""
        with self._lock:
            thread = threading.get_ident()
            if thread not in self._warm_threads:
                self._warm_threads.add(thread)
                if self.interval <= 0:
                    self._sample_cpu(None)  # warm-up: psutil now has a starting point
                    self._last_at = self._clock()
                    return self._latest_or_zero()
                value = self._sample_cpu(self.interval)
            elif self._last_at is not None and self._clock() - self._last_at < self.interval:
                return self._latest_or_zero()
            else:
                value = self._sample_cpu(None)
            self._last_at = self._clock()
            self.add(value)
            return float(value)

    def _latest_or_zero(self) -> float:
        latest = self.latest
        return 0.0 if latest is None else latest


def _psutil_cpu_percent(interval: float | None) -> float:
    """``psutil.cpu_percent``, imported on first use so this module loads without psutil."""
    import psutil

    return psutil.cpu_percent(interval)
