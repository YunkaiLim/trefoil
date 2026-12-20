"""Small read-only helpers around the ``git`` command line."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

from trefoil.config import STATE_DIR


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


def changed_paths(root: Path, base: str, state_dir: Path | None = None) -> tuple[list[str] | None, str]:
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
    state = state_dir or root / STATE_DIR
    return sorted(p for p in paths if not (root / p).is_relative_to(state)), ""


def project_files(root: Path, ignore: Sequence[str] = ()) -> list[str]:
    """Project files as POSIX paths relative to ``root``.

    Uses git (tracked files plus untracked files that are not ignored) when it can,
    else walks the folder. Any path with a component named in ``ignore`` is left out.
    """
    root = Path(root)
    skip = set(ignore)
    code, out = git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    if code == 0:
        names = [name for name in out.split("\0") if name]
    else:
        names = []
        for folder, subfolders, filenames in os.walk(root):
            subfolders[:] = sorted(name for name in subfolders if name not in skip and name != ".git")
            names.extend((Path(folder) / name).relative_to(root).as_posix() for name in filenames)
    return sorted({name for name in names if not skip.intersection(name.split("/")) and (root / name).is_file()})
