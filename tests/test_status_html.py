"""``trefoil gov status --html``: the page from synthetic fixtures, compared with a stored
snapshot, plus the recording of hardware readings by the governor loops.

Regenerate the snapshot with ``TREFOIL_UPDATE_SNAPSHOTS=1`` and read the diff."""

from __future__ import annotations

import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from trefoil.cli import EXIT_OK, EXIT_USAGE, Services, main
from trefoil.hardware import FakeBackend
from trefoil.hardware.fake import IDLE
from trefoil.hardware.history import history_path, load_samples

from conftest import Capture, ManualClock

FIXTURES = Path(__file__).parent / "fixtures" / "status_html"
NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


class StaticPueue:
    """Answers ``pueue status --json`` from the fixture; any other call fails the test."""

    def __init__(self, text: str | None = None, fail: bool = False):
        self.text = text if text is not None else (FIXTURES / "status.json").read_text(encoding="utf-8")
        self.fail = fail
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        args = list(argv[1:])
        self.calls.append(args)
        assert args == ["status", "--json"], f"the status page may only read the queue, not {args}"
        if self.fail:
            return SimpleNamespace(returncode=2, stdout="", stderr="Error: connection to the daemon refused")
        return SimpleNamespace(returncode=0, stdout=self.text, stderr="")


def project(root: Path) -> Path:
    shutil.copy(FIXTURES / "trefoil.toml", root / "trefoil.toml")
    state = root / ".trefoil"
    state.mkdir(exist_ok=True)
    for name in ("governor.jsonl", "hardware.jsonl", "report_state.json"):
        shutil.copy(FIXTURES / name, state / name)
    return root


def run(root: Path, *argv: str, pueue=None, clock=None):
    capture = Capture()
    services = Services(backend=lambda config: FakeBackend(IDLE), adapters=lambda config: {},
                        clock=clock or ManualClock(NOW), out=capture.out, err=capture.err, pueue_run=pueue or StaticPueue())
    code = main(["--project", str(root), *argv], services)
    return code, capture.out.getvalue(), capture.err.getvalue()


def test_the_page_matches_the_snapshot(root):
    pueue = StaticPueue()
    code, out, err = run(project(root), "gov", "status", "--html", "-", "--utc", pueue=pueue)
    assert (code, err) == (EXIT_OK, "")
    page = out
    expected = FIXTURES / "expected.html"
    if os.environ.get("TREFOIL_UPDATE_SNAPSHOTS"):
        expected.write_text(page, encoding="utf-8", newline="\n")
    assert page == expected.read_text(encoding="utf-8")
    assert pueue.calls == [["status", "--json"]]  # read only


def test_the_page_says_what_the_issue_asks_for(root):
    _, page, _ = run(project(root), "gov", "status", "--html", "-", "--utc")
    # lanes with caps, the scaled cap and the account cap; counts per lane from the queue
    assert "codex <span class=\"muted\">cap 2, scaled to 1</span>" in page
    assert "claude <span class=\"muted\">cap 1, account team cap 2</span>" in page
    assert "queue group agents: parallel 2, running" in page
    codex = page[page.index("<h3>codex"):]
    codex = codex[:codex.index("</section>")]
    assert re.findall(r"<span>(\d+)</span><small>(\w+)</small>", codex) == [
        ("2", "running"), ("0", "paused"), ("3", "held"), ("0", "stashed"), ("0", "queued")]
    # each held task with its reasons, escaped
    assert "#3 codex engine &lt;bake&gt; (stashed)" in page
    assert "<li>free RAM 7100 MB is below the 8192 MB minimum</li>" in page
    assert "#7 claude release notes &amp; changelog (stashed)" in page
    assert "refused by a guard: time-box-required" in page
    # the hardware trend: three inline SVG charts with the absolute limits
    assert page.count("<svg ") == 3
    assert "minimum free 8.0 GB" in page and "maximum used 5.9 GB" in page and "limit 85 %" in page
    assert "folded into 1.5-minute buckets" in page
    # quota window, dated effort cap, full power, the last report and the last record
    assert "<td>codex</td>" in page and "2026-01-05 15:00" in page
    assert "lane claude is capped at high until 2026-01-06T00:00:00+00:00" in page
    assert "<b>Full power</b>off" in page
    assert "<b>Last report</b>2026-01-05 11:15" in page
    assert "<b>Last decision record</b>2026-01-05 11:59 (shadow mode)" in page


def test_the_page_is_self_contained_and_follows_the_colour_scheme(root):
    _, page, _ = run(project(root), "gov", "status", "--html", "-", "--utc")
    assert "http://" not in page and "https://" not in page and "//" not in page.replace("<!DOCTYPE", "")
    assert "<script" not in page and "<link" not in page and "@import" not in page and "url(" not in page
    assert '<meta name="viewport" content="width=device-width, initial-scale=1">' in page
    assert "@media (prefers-color-scheme:dark)" in page
    assert "<img" not in page


def test_the_page_is_written_to_a_file(root, tmp_path):
    target = tmp_path / "out" / "status.html"
    code, out, _ = run(project(root), "gov", "status", "--html", str(target), "--utc")
    assert code == EXIT_OK and out.strip() == f"status page written to {target}"
    assert target.read_text(encoding="utf-8") == (FIXTURES / "expected.html").read_text(encoding="utf-8")
    assert not list(target.parent.glob("*.tmp"))


def test_an_unreadable_queue_still_gives_a_page(root):
    code, page, _ = run(project(root), "gov", "status", "--html", "-", "--utc", pueue=StaticPueue(fail=True))
    assert code == EXIT_OK
    assert "the queue could not be read, so the counts come from the decision log only" in page
    assert "#3 codex engine &lt;bake&gt;" in page  # held tasks still come from the log


def test_an_empty_project_gives_a_page_that_says_so(root):
    code, page, _ = run(root, "gov", "status", "--html", "-", "--utc")
    assert code == EXIT_OK
    assert "No governed lanes" in page and "Nothing is held." in page
    assert "No readings in the last 6 h" in page and "<b>Last decision record</b>none yet" in page


def test_hours_are_checked(root):
    for value in ("0", "-1", "49"):
        code, _, err = run(project(root), "gov", "status", "--html", "-", "--hours", value)
        assert code == EXIT_USAGE and "--hours must be above 0 and at most 48" in err


def test_a_shorter_window_shows_fewer_readings(root):
    _, page, _ = run(project(root), "gov", "status", "--html", "-", "--utc", "--hours", "1")
    assert "Hardware, last 1 h" in page and "60 readings." in page and "buckets" not in page


def test_the_plain_status_is_unchanged_by_the_new_options(root):
    code, out, _ = run(project(root), "gov", "status")
    assert code == EXIT_OK and "<html" not in out and "last record:" in out


def test_shadow_and_run_store_hardware_readings_and_explain_does_not(root):
    (root / "trefoil.toml").write_text('[lanes.codex]\nmax_parallel = 1\n[governor.groups]\nagents = "codex"\n',
                                       encoding="utf-8")
    empty = json.dumps({"tasks": {}, "groups": {"agents": {"status": "Running", "parallel_tasks": 1}}})
    clock = ManualClock(NOW)
    code, _, _ = run(root, "gov", "shadow", "--once", pueue=_Queue(empty), clock=clock)
    assert code == EXIT_OK
    samples = load_samples(history_path(root / ".trefoil"))
    assert len(samples) == 1 and samples[0].at == NOW
    assert (samples[0].ram_free_mb, samples[0].vram_used_mb, samples[0].gpu_count) == (28000.0, 1000.0, 1)
    run(root, "gov", "explain", "1", pueue=_Queue(empty), clock=clock)
    assert len(load_samples(history_path(root / ".trefoil"))) == 1


class _Queue(StaticPueue):
    """A queue for the loops: answers status and accepts nothing else."""

    def __call__(self, argv, **kwargs):
        args = list(argv[1:])
        if args != ["status", "--json"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return super().__call__(argv, **kwargs)
