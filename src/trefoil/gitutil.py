"""Small read-only helpers around the ``git`` command line."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


def git(root: Path, *args: str, timeout: float = 60.0) -> tuple[int, str]:
    """Run ``git`` in ``root``. Returns ``(exit code, stdout)``; ``(-1, reason)`` when git cannot run."""
    executable = shutil.which("git")
    if executable is None:
        return -1, "git is not installed"
    try:
        done = subprocess.run(
            [executable, *args],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, str(exc)
    return done.returncode, done.stdout if done.returncode == 0 else (done.stderr or done.stdout)


def head_commit(root: Path) -> str | None:
    code, out = git(root, "rev-parse", "HEAD")
    return out.strip() if code == 0 and out.strip() else None


def changed_paths(root: Path, base: str) -> tuple[list[str] | None, str]:
    """Paths that differ from ``base`` in the working tree, plus untracked files.

    Returns ``(paths, "")`` or ``(None, reason)``.
    """
    code, diff = git(root, "diff", "--name-only", "-z", base, "--")
    if code != 0:
        return None, f"git diff against {base!r} failed: {diff.strip() or 'unknown error'}"
    code, untracked = git(root, "ls-files", "--others", "--exclude-standard", "-z")
    if code != 0:
        return None, f"git ls-files failed: {untracked.strip() or 'unknown error'}"
    paths = {item for item in (diff + untracked).split("\0") if item}
    return sorted(paths), ""
