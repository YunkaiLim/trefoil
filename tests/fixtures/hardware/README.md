# Synthetic GPU-tool and /proc output

Written by hand in the shape of each tool's documented output. No real machine produced them, and the card names and numbers are invented. When a real run disagrees with one of these, add the real output (with names and serial numbers removed) next to it and a test for it.

- `nvidia-smi-single.csv`, `nvidia-smi-multi.csv`: `nvidia-smi --query-gpu=index,name,memory.used,memory.total,temperature.gpu,power.draw,utilization.gpu --format=csv,noheader,nounits`. The multi-GPU file has a name with a comma, `[N/A]` and `[Not Supported]` readings, and one card with no memory reading.
- `nvidia-smi-no-devices.txt`: what the tool prints when the driver sees no card.
- `rocm-smi-single.json`: `rocm-smi --showproductname --showmeminfo vram --showtemp --showpower --showuse --json` on one card, with the older field spellings (`Card series`, `Average Graphics Package Power (W)`).
- `rocm-smi-multi.json`: three cards with the newer spellings (`Card Series`, `Current Socket Graphics Package Power (W)`), a card that reports only a junction temperature, `N/A` readings, a `system` entry that is not a card, card numbers that sort wrong as text (`card2`, `card10`), and a card without VRAM readings.
- `rocm-smi-warning-preamble.txt`: warning lines printed before the JSON.
- `rocm-smi-no-gpu.txt`: no JSON at all.
- `meminfo`, `meminfo-old-kernel`: `/proc/meminfo` with and without `MemAvailable` (kernels before 3.14).
- `proc-stat-1`, `proc-stat-2`: two readings of `/proc/stat` taken one interval apart.
