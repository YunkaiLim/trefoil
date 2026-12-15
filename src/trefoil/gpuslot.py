"""The gpu-heavy slot counted by use, not by task (GOVERNOR.md 8.13, opt-in).

A task that declared ``slot:gpu-heavy`` holds one unit of the slot for as long as it
runs, even while it does CPU work with the engine closed. A task that also declares
the lock file it keeps while it uses the GPU (``gpu_lock`` on its card, or on its
lane) holds the unit only while that file exists.

The rule only ever stops counting a claim; it never touches a task. It is conservative:
whenever the answer is not a clear "the file is absent", the claim is counted.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

CARD_KEY = "gpu_lock"
Stat = Callable[[Path], os.stat_result]


def lock_file(card: Mapping[str, Any], lane_lock: str, working_dir: str, root: Path) -> tuple[Path | None, str]:
    """``(path, where it was declared)``: the card's ``gpu_lock``, else the lane's. A relative
    path is read from the task's working directory (the project root when the queue gave none).
    ``(None, why)`` when a declared value cannot be used."""
    raw, source = card.get(CARD_KEY), "the card"
    if raw is None:
        raw, source = lane_lock or None, "the lane"
    if raw is None:
        return None, ""
    if not isinstance(raw, str) or not raw.strip():
        return None, f"gpu_lock on {source} is not a path"
    path = Path(raw.strip())
    if not path.is_absolute():
        path = (Path(working_dir) if working_dir else Path(root)) / path
    return path, source


def unused(path: Path, stat_file: Stat = os.stat) -> tuple[bool, str]:
    """``(True, "")`` only when the lock file is clearly absent: its folder exists and is a
    folder, and the file is not in it. Otherwise ``(False, why)``; ``why`` is empty when the
    file simply exists, and says what could not be checked when the answer is unsure."""
    try:
        stat_file(path)
        return False, ""
    except FileNotFoundError:
        pass
    except OSError as exc:
        return False, f"{path.as_posix()} cannot be checked ({exc.strerror or exc})"
    try:
        parent = stat_file(path.parent)
    except OSError:
        return False, f"the folder of {path.as_posix()} does not exist or cannot be read"
    if not stat.S_ISDIR(parent.st_mode):
        return False, f"the folder of {path.as_posix()} is not a folder"
    return True, ""
