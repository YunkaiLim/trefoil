"""The acceptance gate: evidence checks that run outside the agent.

Missing evidence is a failed check, never a skipped one.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import re
import subprocess
import xml.etree.ElementTree as ElementTree
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from trefoil import gatebaseline, procs
from trefoil.cards import Check
from trefoil.gitutil import changed_paths

_TAIL_CHARS = 2000
_MAX_REPORT_BYTES = 50 * 1024 * 1024
_IMAGE_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "PNG"),
    (b"\xff\xd8\xff", "JPEG"),
    (b"GIF87a", "GIF"),
    (b"GIF89a", "GIF"),
    (b"BM", "BMP"),
)


@dataclass(frozen=True)
class GateContext:
    root: Path  # relative paths in checks resolve against this
    start_commit: str | None = None  # git HEAD when the job started
    state_dir: Path | None = None
    today: date | None = None  # for the age of baseline entries; None: the current UTC date


@dataclass(frozen=True)
class CheckResult:
    kind: str
    description: str
    passed: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "description": self.description, "passed": self.passed, "detail": self.detail}


@dataclass(frozen=True)
class GateResult:
    results: tuple[CheckResult, ...]

    @property
    def passed(self) -> bool:
        return bool(self.results) and all(result.passed for result in self.results)

    @property
    def failures(self) -> tuple[CheckResult, ...]:
        return tuple(result for result in self.results if not result.passed)

    def to_list(self) -> list[dict[str, Any]]:
        return [result.to_dict() for result in self.results]


def evaluate(checks: Sequence[Check], ctx: GateContext) -> GateResult:
    """Run every check, even after a failure, so the evidence is complete."""
    results = []
    for check in checks:
        try:
            passed, detail = _RUNNERS[check.kind](check.spec, ctx)
        except Exception as exc:  # a broken check must fail the gate, not crash the worker
            passed, detail = False, f"check could not run: {type(exc).__name__}: {exc}"
        results.append(CheckResult(check.kind, check.describe(), passed, detail))
    return GateResult(tuple(results))


def _command(spec: dict[str, Any], ctx: GateContext) -> tuple[bool, str]:
    run = spec["run"]
    # A descendant can keep inherited pipes open even after the shell exits.
    # Spool to a file so collecting the tail never waits for EOF from a pipe.
    with tempfile.TemporaryFile() as output:
        try:
            child = subprocess.Popen(
                run, shell=isinstance(run, str), cwd=ctx.root,
                stdout=output, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                start_new_session=os.name != "nt",
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            )
        except OSError as exc:
            return False, f"could not start: {exc}"
        try:
            child.wait(timeout=spec["timeout_s"])
        except subprocess.TimeoutExpired:
            procs.terminate_own_child(child, grace_s=0.25)
            child.wait(timeout=0.25)
            return False, f"timed out after {spec['timeout_s']:.0f}s"
        output.seek(max(0, output.tell() - 4 * _TAIL_CHARS))
        tail = output.read(4 * _TAIL_CHARS).decode("utf-8", "replace").strip()[-_TAIL_CHARS:]
    detail = f"exit code {child.returncode}" + (f"\n{tail}" if tail else "")
    return child.returncode == 0, detail


def _file_exists(spec: dict[str, Any], ctx: GateContext) -> tuple[bool, str]:
    path = _resolve(spec["path"], ctx)
    if not path.is_file():
        return False, f"missing: {spec['path']}"
    size = path.stat().st_size
    if size == 0:
        return False, f"empty file: {spec['path']}"
    return True, f"{size} bytes"


def _file_matches(spec: dict[str, Any], ctx: GateContext) -> tuple[bool, str]:
    path = _resolve(spec["path"], ctx)
    if not path.is_file():
        return False, f"missing: {spec['path']}"
    if "sha256" in spec:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return digest == spec["sha256"], f"SHA-256 is {digest}"
    text = path.read_text(encoding="utf-8", errors="replace")
    if "contains" in spec:
        found = spec["contains"] in text
        return found, "text found" if found else "text not found"
    match = re.search(spec["pattern"], text, re.MULTILINE)
    return match is not None, f"matched {match.group(0)[:200]!r}" if match else "pattern not found"


def _test_report(spec: dict[str, Any], ctx: GateContext) -> tuple[bool, str]:
    path = _resolve(spec["path"], ctx)
    if not path.is_file():
        return False, f"missing: {spec['path']}"
    if path.stat().st_size > _MAX_REPORT_BYTES:
        return False, "report is larger than 50 MB"
    try:
        root = ElementTree.parse(path).getroot()
    except ElementTree.ParseError as exc:
        return False, f"not a readable JUnit XML report: {exc}"
    found = gatebaseline.cases(root)
    if not found:
        return False, "the report has no test cases"  # an empty report is never evidence, with or without a baseline
    if not spec.get("baseline"):
        passed = sum(case.outcome == gatebaseline.PASSED for case in found)
        skipped = sum(case.outcome == gatebaseline.SKIPPED for case in found)
        failed = len(found) - passed - skipped
        detail = f"{passed} passed, {failed} failed, {skipped} skipped"
        if failed:
            return False, detail
        if passed < spec["min_passed"]:
            return False, f"{detail}; needs at least {spec['min_passed']} passed"
        return True, detail
    today = ctx.today or datetime.now(timezone.utc).date()
    try:
        known = gatebaseline.load(_resolve(spec["baseline"], ctx), today)
    except gatebaseline.BaselineError as exc:  # a baseline that cannot be read covers nothing
        return False, f"baseline {spec['baseline']} cannot be used: " + "; ".join(exc.problems)
    result = gatebaseline.compare(found, known, today, spec.get("stale_days", gatebaseline.DEFAULT_STALE_DAYS))
    detail = result.detail()
    if not result.ok:
        return False, detail
    if result.passed < spec["min_passed"]:
        return False, f"{detail}; needs at least {spec['min_passed']} passed"
    return True, detail


def _screenshot(spec: dict[str, Any], ctx: GateContext) -> tuple[bool, str]:
    path = _resolve(spec["path"], ctx)
    if not path.is_file():
        return False, f"missing: {spec['path']}"
    with path.open("rb") as handle:
        head = handle.read(16)
    size = path.stat().st_size
    kind = next((name for signature, name in _IMAGE_SIGNATURES if head.startswith(signature)), None)
    if kind is None and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        kind = "WebP"
    if kind is None:
        return False, f"not an image file (unknown signature): {spec['path']}"
    return True, f"{kind} image, {size} bytes"


def _diff_paths(spec: dict[str, Any], ctx: GateContext) -> tuple[bool, str]:
    base = spec.get("base") or ctx.start_commit
    if not base:
        return False, "no base revision: the project was not a git repository with a commit when the job started"
    paths, problem = changed_paths(ctx.root, base, ctx.state_dir)
    if paths is None:
        return False, problem
    patterns = [glob_to_regex(glob) for glob in spec["allowed"]]
    outside = [path for path in paths if not any(pattern.fullmatch(path) for pattern in patterns)]
    if outside:
        shown = ", ".join(outside[:20]) + (f" and {len(outside) - 20} more" if len(outside) > 20 else "")
        return False, f"changed outside the allowed paths: {shown}"
    return True, f"{len(paths)} changed path(s), all allowed"


def glob_to_regex(glob: str) -> re.Pattern[str]:
    """Translate a path glob: ``*`` stays inside one directory, ``**`` crosses them."""
    glob = glob.replace("\\", "/")
    out = []
    index = 0
    while index < len(glob):
        if glob.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
        elif glob.startswith("**", index):
            out.append(".*")
            index += 2
        elif glob[index] == "*":
            out.append("[^/]*")
            index += 1
        elif glob[index] == "?":
            out.append("[^/]")
            index += 1
        else:
            out.append(re.escape(glob[index]))
            index += 1
    return re.compile("".join(out))


def _resolve(path: str, ctx: GateContext) -> Path:
    candidate = Path(path)
    return candidate if candidate.is_absolute() else ctx.root / candidate


_RUNNERS = {
    "command": _command,
    "file_exists": _file_exists,
    "file_matches": _file_matches,
    "test_report": _test_report,
    "screenshot": _screenshot,
    "diff_paths": _diff_paths,
}
