"""Which GPU probe reads this machine, and why.

``[hardware] gpu_probe`` names one probe, or ``"auto"`` to pick one from what is
installed. The choice is made once, when the configuration loads, so the scheduler,
the governor and ``trefoil doctor`` all see the same concrete probe and its reason.
"""

from __future__ import annotations

import platform
import shutil
from collections.abc import Callable
from dataclasses import dataclass

GPU_PROBES = ("nvml", "nvidia-smi", "rocm-smi", "none", "auto")
DEFAULT_GPU_PROBE = "nvml"
MACOS = "Darwin"

MACOS_NO_GPU = (
    "no GPU probe on macOS: nvidia-smi and rocm-smi do not run there, so GPU work is not "
    "checked against VRAM limits; RAM and CPU limits still apply (Apple silicon GPUs share system RAM)"
)


@dataclass(frozen=True)
class ProbeChoice:
    name: str  # the probe that reads: nvml | nvidia-smi | rocm-smi | none
    setting: str  # what [hardware] gpu_probe says; "" when it is not set
    reason: str


def choose_gpu_probe(
    setting: str | None,
    *,
    system: str | None = None,
    which: Callable[[str], str | None] | None = None,
) -> ProbeChoice:
    """The probe for ``setting`` (``None`` when ``[hardware] gpu_probe`` is not set).

    ``auto`` picks, in this order: nothing on macOS (no vendor tool runs there);
    ``nvidia-smi`` when it is on PATH (it ships with the NVIDIA driver on Windows and
    Linux); ``rocm-smi`` when it is on PATH (it ships with ROCm); otherwise ``nvml``,
    which fails with a note when there is no NVIDIA driver, so GPU work with a VRAM
    limit waits instead of running unchecked. ``auto`` never picks ``none`` outside
    macOS: a machine without a GPU says so with an explicit ``"none"``.

    ``system`` and ``which`` default to ``platform.system()`` and ``shutil.which``;
    tests pass fakes. Raises ``ValueError`` for an unknown setting.
    """
    system = system if system is not None else platform.system()
    which = which or shutil.which
    if setting is not None and setting not in GPU_PROBES:
        raise ValueError(f"unknown GPU probe {setting!r}; expected one of {', '.join(GPU_PROBES)}")
    mac_hint = ' (on macOS set gpu_probe = "none" or "auto")' if system == MACOS else ""
    if setting is None:
        return ProbeChoice(DEFAULT_GPU_PROBE, "", f"the default; [hardware] gpu_probe is not set{mac_hint}")
    if setting != "auto":
        hint = mac_hint if setting != "none" else ""
        return ProbeChoice(setting, setting, f'set in the configuration ([hardware] gpu_probe = "{setting}"){hint}')
    if system == MACOS:
        return ProbeChoice("none", setting, f"auto on macOS: {MACOS_NO_GPU}")
    nvidia, amd = which("nvidia-smi"), which("rocm-smi")
    if nvidia:
        also = '; rocm-smi is on PATH too, set gpu_probe = "rocm-smi" to read the AMD GPU instead' if amd else ""
        return ProbeChoice("nvidia-smi", setting, f"auto: nvidia-smi found at {nvidia}{also}")
    if amd:
        return ProbeChoice("rocm-smi", setting, f"auto: rocm-smi found at {amd}")
    return ProbeChoice(
        "nvml",
        setting,
        "auto: neither nvidia-smi nor rocm-smi is on PATH, so NVML is tried; without an NVIDIA driver it "
        'reports no GPU and GPU work with a VRAM limit waits (set gpu_probe = "none" on a machine without a GPU)',
    )


def none_note(system: str | None = None) -> str:
    """What ``gpu_probe = "none"`` reads as on this system."""
    system = system if system is not None else platform.system()
    if system == MACOS:
        return f'{MACOS_NO_GPU} ([hardware] gpu_probe = "none")'
    return 'GPU readings switched off ([hardware] gpu_probe = "none")'
