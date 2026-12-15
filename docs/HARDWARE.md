# Hardware backends

Trefoil reads the machine to decide whether new work may start (REQUIREMENTS "Hardware guard", v1.1 item 7). It only reads. No probe changes a clock, a fan, a power limit or a process. `trefoil doctor` prints every reading, the GPU probe in use and why it was chosen.

## What reads what

| Reading | Windows | Linux | macOS |
| --- | --- | --- | --- |
| RAM | psutil | psutil, else `/proc/meminfo` | psutil |
| CPU (averaged, D34) | psutil | psutil, else `/proc/stat` | psutil |
| Free disk | psutil | psutil, else `shutil.disk_usage` | psutil |
| GPU | `nvml` or `nvidia-smi` | `nvidia-smi`, `nvml` or `rocm-smi` | none |

psutil is a dependency and is the normal path everywhere. The Linux fallback is for an install where psutil cannot be imported or cannot read memory (a missing wheel, a locked-down `/sys`). `doctor` then says `RAM read from /proc/meminfo (...)` and why. On a kernel older than 3.14, which has no `MemAvailable`, free + buffers + page cache stands in for "available"; that overstates free RAM a little. Off Linux there is no fallback: a backend that cannot read RAM makes `doctor` report the error and the governor log `cannot read the hardware` for that tick.

## GPU probes

`[hardware] gpu_probe` names the probe:

| Value | Reads | Notes |
| --- | --- | --- |
| `nvml` (default) | NVIDIA through the `nvidia-ml-py` bindings | fastest; fails with a note when there is no NVIDIA driver |
| `nvidia-smi` | NVIDIA through the driver's own `nvidia-smi --query-gpu ... --format=csv` | use it when the bindings are missing or disagree with the driver |
| `rocm-smi` | AMD through ROCm's `rocm-smi --showproductname --showmeminfo vram --showtemp --showpower --showuse --json` | used VRAM, total VRAM, edge temperature (junction when there is no edge sensor), average or current package power, GPU use |
| `none` | nothing | GPU checks are off: GPU work is not held for VRAM, and the reading says so |
| `auto` | one of the above | chosen when the configuration loads; see below |

Every probe returns readings for each card plus a note. A reading the card does not report (`[N/A]`, `[Not Supported]`, `N/A`) is unknown, not zero. A card without a usable VRAM reading is left out and named in the note. A tool that is missing, fails, prints something unreadable or does not answer within 10 s gives no readings and a note saying which. GPU work with a VRAM limit then waits (GOVERNOR 8.1) unless the probe is `none`.

### `auto`

`auto` picks once, when `trefoil.toml` is loaded, so the scheduler, the governor and `doctor` agree:

1. On macOS: `none`. Neither `nvidia-smi` nor `rocm-smi` runs there. RAM and CPU limits still apply, and on Apple silicon the GPU shares system RAM, so the RAM limits cover GPU work too.
2. `nvidia-smi` when it is on `PATH` (it ships with the NVIDIA driver on Windows and Linux). If `rocm-smi` is on `PATH` too, the reason says so; set `gpu_probe = "rocm-smi"` to read the AMD card instead.
3. `rocm-smi` when it is on `PATH`.
4. Otherwise `nvml`. Without an NVIDIA driver it reports no GPU, and GPU work with a VRAM limit waits. `auto` never picks `none` outside macOS: a machine without a GPU says so with an explicit `gpu_probe = "none"`, so a driver tool that is merely missing from `PATH` cannot switch the GPU checks off.

`doctor` shows the result, for example:

```
Hardware (backend: system)
  GPU probe: rocm-smi (auto: rocm-smi found at /opt/rocm/bin/rocm-smi)
```

A probe named in the configuration shows `set in the configuration ([hardware] gpu_probe = "...")`; with no setting it shows `the default; [hardware] gpu_probe is not set`. On macOS a probe other than `none` or `auto` adds a hint to change it.

## Per system

- **Windows + NVIDIA**: unchanged. `nvml` (default) or `nvidia-smi`.
- **Linux + NVIDIA**: `gpu_probe = "nvidia-smi"` or `"auto"`. `nvml` works too when the bindings match the driver.
- **Linux + AMD**: install ROCm so `rocm-smi` is on `PATH` (usually `/opt/rocm/bin`), then `gpu_probe = "rocm-smi"` or `"auto"`.
- **macOS**: `gpu_probe = "none"` or `"auto"`. Set absolute RAM limits (`ram_free_mb_min`), because GPU memory comes out of system RAM on Apple silicon.
- **No GPU**: `gpu_probe = "none"`.

## Adding a backend

A GPU probe is any object with `read() -> (tuple[GpuReading, ...], note)` (`trefoil.hardware.base.GpuProbe`). Keep the parser a pure function of the tool's text, run the tool through `trefoil.hardware.tool.run_tool` (no console window on Windows, a timeout, every failure a note), add the name to `GPU_PROBES` in `trefoil.hardware.select` and to `gpu_probe_for`, and add fixture output to `tests/fixtures/hardware/` with tests for N/A fields and several cards.
