"""A scripted backend for tests and dry runs. It never looks at the real machine."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from trefoil.hardware.base import GpuReading, HardwareReading

IDLE = HardwareReading(
    cpu_percent=5.0,
    ram_used_mb=4_000.0,
    ram_total_mb=32_000.0,
    gpus=(GpuReading(index=0, name="Fake GPU", vram_used_mb=1_000.0, vram_total_mb=24_000.0, temperature_c=40.0, power_w=30.0),),
)
NO_GPU = HardwareReading(cpu_percent=5.0, ram_used_mb=4_000.0, ram_total_mb=32_000.0, gpu_note="fake backend without a GPU")


class FakeBackend:
    name = "fake"

    def __init__(self, readings: HardwareReading | Iterable[HardwareReading] | Callable[[], HardwareReading] = IDLE):
        """``readings`` is one reading (returned forever), a sequence (the last one
        repeats), or a callable producing the next reading."""
        self.reads = 0
        if callable(readings):
            self._next = readings
        else:
            sequence = [readings] if isinstance(readings, HardwareReading) else list(readings)
            if not sequence:
                raise ValueError("FakeBackend needs at least one reading")
            self._next = lambda: sequence[min(self.reads - 1, len(sequence) - 1)]

    def read(self) -> HardwareReading:
        self.reads += 1
        return self._next()
