"""The opt-in rendering test as a contest: one recorded match, one viewer per lane, one comparison page.

Nothing here runs unless the owner asks for it: writing a 3D viewer costs a lane real quota and
says nothing about how it plays. Every lane gets the same brief and the same record; what comes
back is read without being run (``render_task.check``) and kept; ``page`` puts every kept viewer
into one page the owner opens in a browser, where the viewers run in sandboxed frames."""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from trefoil import ledger
from trefoil.adapters.base import AgentAdapter, RunRequest
from trefoil.arena import render_task, store
from trefoil.arena.contest import MARKER_FILE, ContestError
from trefoil.gitutil import git

VIEWER_FILE = "viewer.html"
RECORD_FILE = "record.json"
TASK_FILE = "TASK.md"
PAGE_FILE = "compare.html"
_HTML_BLOCK = re.compile(r"```html[^\n]*\n(.*?)```", re.DOTALL | re.IGNORECASE)

PROMPT = """\
Do the task in TASK.md in this folder. The recorded match it speaks of is in record.json, for you to
test against; your file must read it from window.ARENA_RECORD and must not copy it in. Write your
answer to viewer.html in this folder and change nothing else. You are alone on this task: there is
nobody to ask. Do not use the network.
"""


@dataclass(frozen=True)
class Prepared:
    folder: Path
    files: tuple[str, ...]
    prompt: str


def render_dir(state_dir: Path) -> Path:
    return store.arena_dir(state_dir) / "render"


def _load(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def reference(state_dir: Path, seed: int) -> dict[str, Any]:
    """The one recorded match every lane draws. Made once from the baselines and kept, so a lane
    that is asked later gets the very same record."""
    path = render_dir(state_dir) / RECORD_FILE
    kept = _load(path)
    if isinstance(kept, dict) and kept.get("frames"):
        return kept
    from trefoil.arena.games import raid  # only this test needs the game

    bots = [raid.greedy_bot, raid.Reference(), raid.Reference(margin=0, leash=99)]
    record = raid.record_match(bots, seed, [f"seat {seat}" for seat in range(len(bots))])
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, separators=(",", ":")), encoding="utf-8")
    except OSError as exc:
        raise ContestError(f"cannot keep the reference match: {exc}") from exc
    return record


def prepare(lane: str, folder: Path, *, state_dir: Path, seed: int) -> Prepared:
    """Fill ``folder`` with the brief and the record, and nothing else."""
    if not store.NAME.fullmatch(lane):
        raise ContestError(f"'{lane}' is not a usable lane name (letters, digits, '-' and '_')")
    record = reference(state_dir, seed)
    folder = Path(folder)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        if any(folder.iterdir()):
            raise ContestError(f"{folder} is not empty; a lane's folder must hold only its own task")
        (folder / TASK_FILE).write_text(render_task.spec(record), encoding="utf-8")
        (folder / RECORD_FILE).write_text(json.dumps(record, separators=(",", ":")), encoding="utf-8")
        (folder / MARKER_FILE).write_text(json.dumps({"task": "render", "lane": lane}), encoding="utf-8")
    except OSError as exc:
        raise ContestError(f"cannot prepare {folder}: {exc}") from exc
    return Prepared(folder, (TASK_FILE, RECORD_FILE, MARKER_FILE), PROMPT)


def prepared_for(folder: Path) -> dict | None:
    marker = _load(Path(folder) / MARKER_FILE)
    return marker if isinstance(marker, dict) and marker.get("task") == "render" else None


def _viewer(folder: Path | None, reply: str) -> str | None:
    if folder is not None:
        path = Path(folder) / VIEWER_FILE
        try:
            # Read a little past the cap so an oversized file is named as one, never read whole.
            if path.is_file() and not path.is_symlink() and path.stat().st_size <= 4 * render_task.MAX_BYTES:
                return path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            return None
    blocks = _HTML_BLOCK.findall(reply or "")
    return blocks[-1] if blocks else None


def collect(
    lane: str, folder: Path | None, reply: str = "", *, state_dir: Path, clock: Callable[[], datetime], how: str,
    model: str = "", tokens: int | None = None, seconds: float | None = None,
) -> dict:
    """Take ``viewer.html`` from the folder (or, failing that, from the reply), read it without
    running it, and keep it. A viewer with problems is kept as rejected and replaces nothing."""
    if not store.NAME.fullmatch(lane):
        raise ContestError(f"'{lane}' is not a usable lane name (letters, digits, '-' and '_')")
    page = _viewer(folder, reply)
    problems = [f"no {VIEWER_FILE} was handed in"] if page is None else render_task.check(page)
    record = {
        "time": clock().isoformat(), "lane": lane, "how": how, "model": model, "tokens": tokens,
        "seconds": None if seconds is None else round(seconds, 1),
        "bytes": None if page is None else len(page.encode("utf-8")), "cap": render_task.MAX_BYTES,
        "accepted": not problems, "problems": [ledger.text(problem, 200) for problem in problems][:20],
    }
    base = render_dir(state_dir)
    stem = lane if not problems else f"{lane}.rejected"
    try:
        base.mkdir(parents=True, exist_ok=True)
        if page is not None:
            (base / f"{stem}.html").write_text(page[:4 * render_task.MAX_BYTES], encoding="utf-8", newline="\n")
        (base / f"{stem}.json").write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError as exc:
        raise ContestError(f"cannot keep the viewer: {exc}") from exc
    return record


def write(
    lane: str, adapter: AgentAdapter, *, model: str = "", state_dir: Path, seed: int, timeout_s: int,
    clock: Callable[[], datetime], scratch_parent: Path,
) -> dict:
    """One viewer-writing call to the lane's CLI. A failed call records nothing."""
    try:
        root = Path(tempfile.mkdtemp(prefix="trefoil-arena-render-", dir=scratch_parent))
    except OSError as exc:
        raise ContestError(f"no scratch folder: {exc}") from exc
    try:
        prepared = prepare(lane, root / "sandbox", state_dir=state_dir, seed=seed)
        git(prepared.folder, "init", "-q")  # so a CLI treats the folder as its own project
        result = adapter.run(RunRequest(
            prompt=prepared.prompt, cwd=prepared.folder, job_dir=root / "job", canary=True, timeout_s=timeout_s,
            model=model,
        ))
        if not result.ok:
            reason = result.error or ("timed out" if result.timed_out else f"exit code {result.exit_code}")
            raise ContestError(f"the {lane} run failed ({reason}); nothing was recorded")
        return collect(
            lane, prepared.folder, result.final_text, state_dir=state_dir, clock=clock, how="cli",
            model=result.model or model, tokens=result.tokens_used, seconds=result.duration_s,
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def entries(state_dir: Path) -> dict[str, str]:
    """Every lane's kept viewer, by lane name."""
    found: dict[str, str] = {}
    base = render_dir(state_dir)
    for path in sorted(base.glob("*.json")) if base.is_dir() else ():
        record = _load(path)
        if not isinstance(record, dict) or not record.get("accepted") or path.stem != record.get("lane"):
            continue
        try:
            found[path.stem] = path.with_suffix(".html").read_text(encoding="utf-8")
        except (OSError, ValueError):
            continue
    return found


def page(state_dir: Path) -> str | None:
    """The comparison page for every kept viewer; None when there is no viewer or no record yet."""
    record = _load(render_dir(state_dir) / RECORD_FILE)
    viewers = entries(state_dir)
    if not viewers or not isinstance(record, dict):
        return None
    return render_task.harness(record, viewers)
