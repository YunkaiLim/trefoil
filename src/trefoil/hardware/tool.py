"""Running a vendor's GPU query tool (``nvidia-smi``, ``rocm-smi``) the same way for every probe.

The probes only query. A failure of any kind becomes a note, never an exception,
so a broken driver tool can not stop a governor tick.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Sequence
from typing import Any

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # no console window flashing up on Windows


def run_tool(
    run: Callable[..., Any],
    argv: Sequence[str],
    *,
    timeout_s: float,
    missing_hint: str,
) -> tuple[str | None, str]:
    """Run ``argv`` and return ``(stdout, "")``, or ``(None, note)`` when it could not answer.

    ``run`` has the signature of ``subprocess.run``; tests pass a fake that returns canned output.
    ``missing_hint`` finishes the note when the program is not found, for example
    ``"is the NVIDIA driver installed?"``.
    """
    exe = argv[0]
    try:
        completed = run(
            list(argv),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            creationflags=NO_WINDOW,
        )
    except FileNotFoundError:
        return None, f"{exe} not found ({missing_hint})"
    except subprocess.TimeoutExpired:
        return None, f"{exe} did not answer within {timeout_s:g} s"
    except Exception as exc:
        return None, f"{exe} could not run: {exc}"
    if completed.returncode != 0:
        detail = first_line(completed.stderr) or first_line(completed.stdout) or "no output"
        return None, f"{exe} failed with exit code {completed.returncode}: {detail}"
    return completed.stdout or "", ""


def first_line(text: str | None) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""
