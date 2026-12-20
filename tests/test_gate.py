import hashlib
import sys

from trefoil.cards import parse_card
from trefoil.gate import GateContext, evaluate, glob_to_regex

from conftest import card_text, init_git, requires_git

JUNIT_PASSING = """<?xml version="1.0"?>
<testsuites><testsuite name="s" tests="3">
  <testcase name="a"/><testcase name="b"/><testcase name="c"><skipped/></testcase>
</testsuite></testsuites>
"""
JUNIT_FAILING = """<?xml version="1.0"?>
<testsuite name="s" tests="2"><testcase name="a"/><testcase name="b"><failure message="boom"/></testcase></testsuite>
"""
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def gate(root, done_when, start_commit=None):
    card = parse_card(card_text(done_when=done_when))
    return evaluate(card.done_when, GateContext(root=root, start_commit=start_commit))


def test_gate_refuses_a_task_whose_evidence_is_missing(root):
    result = gate(root, """
        - file_exists: report.md
        - screenshot: shots/home.png
        - test_report: build/junit.xml
        - file_matches: {path: CHANGELOG.md, contains: fixed}
    """)
    assert not result.passed
    assert [item.detail for item in result.failures] == [
        "missing: report.md", "missing: shots/home.png", "missing: build/junit.xml", "missing: CHANGELOG.md",
    ]


def test_gate_passes_only_when_every_check_passes(root):
    (root / "report.md").write_text("done\n", encoding="utf-8")
    partly = gate(root, """
        - file_exists: report.md
        - file_exists: other.md
    """)
    assert not partly.passed and len(partly.failures) == 1 and len(partly.results) == 2
    assert gate(root, "- file_exists: report.md").passed


def test_an_empty_gate_never_passes(root):
    assert not evaluate((), GateContext(root=root)).passed


def test_command_check_uses_the_exit_code(root):
    ok = gate(root, f"- command: ['{sys.executable}', '-c', 'print(42)']")
    assert ok.passed and ok.results[0].detail == "exit code 0\n42"
    bad = gate(root, f"- command: ['{sys.executable}', '-c', 'import sys; print(7); sys.exit(3)']")
    assert not bad.passed and bad.results[0].detail.startswith("exit code 3")


def test_command_check_runs_in_the_project_root_and_accepts_a_command_line(root):
    (root / "marker.txt").write_text("x", encoding="utf-8")
    line = f'"{sys.executable}" -c "import os,sys; sys.exit(0 if os.path.exists(\'marker.txt\') else 1)"'
    card = parse_card(card_text(done_when="- command: placeholder"))
    check = card.done_when[0]
    check.spec["run"] = line
    assert evaluate([check], GateContext(root=root)).passed


def test_command_check_times_out_and_reports_missing_programs(root):
    slow = gate(root, f"- command: {{run: ['{sys.executable}', '-c', 'import time; time.sleep(5)'], timeout_s: 0.2}}")
    assert not slow.passed and slow.results[0].detail == "timed out after 0s"
    missing = gate(root, "- command: ['trefoil-no-such-program-xyz']")
    assert not missing.passed and missing.results[0].detail.startswith("could not start")


def test_empty_file_is_not_evidence(root):
    (root / "report.md").write_text("", encoding="utf-8")
    result = gate(root, "- file_exists: report.md")
    assert not result.passed and result.results[0].detail == "empty file: report.md"


def test_file_matches_by_text_pattern_and_hash(root):
    (root / "log.txt").write_text("build ok\nTOTAL 12 passed\n", encoding="utf-8")
    digest = hashlib.sha256((root / "log.txt").read_bytes()).hexdigest()
    result = gate(root, f"""
        - file_matches: {{path: log.txt, contains: build ok}}
        - file_matches: {{path: log.txt, pattern: '^TOTAL \\d+ passed$'}}
        - file_matches: {{path: log.txt, sha256: {digest}}}
        - file_matches: {{path: log.txt, contains: failed}}
        - file_matches: {{path: log.txt, sha256: '{'0' * 64}'}}
    """)
    assert [item.passed for item in result.results] == [True, True, True, False, False]
    assert result.results[1].detail == "matched 'TOTAL 12 passed'"


def test_test_report_needs_passes_and_no_failures(root):
    (root / "ok.xml").write_text(JUNIT_PASSING, encoding="utf-8")
    (root / "bad.xml").write_text(JUNIT_FAILING, encoding="utf-8")
    (root / "junk.xml").write_text("not xml", encoding="utf-8")
    result = gate(root, """
        - test_report: ok.xml
        - test_report: {path: ok.xml, min_passed: 3}
        - test_report: bad.xml
        - test_report: junk.xml
    """)
    assert [item.passed for item in result.results] == [True, False, False, False]
    assert result.results[0].detail == "2 passed, 0 failed, 1 skipped"
    assert result.results[1].detail.endswith("needs at least 3 passed")
    assert result.results[2].detail == "1 passed, 1 failed, 0 skipped"
    assert "not a readable JUnit XML report" in result.results[3].detail


def test_screenshot_must_be_a_real_image(root):
    (root / "shot.png").write_bytes(PNG)
    (root / "fake.png").write_text("this is not an image", encoding="utf-8")
    (root / "photo.webp").write_bytes(b"RIFF\x10\x00\x00\x00WEBPVP8 ")
    result = gate(root, """
        - screenshot: shot.png
        - screenshot: fake.png
        - screenshot: photo.webp
    """)
    assert [item.passed for item in result.results] == [True, False, True]
    assert result.results[0].detail == "PNG image, 40 bytes"


def test_glob_translation():
    assert glob_to_regex("src/**").fullmatch("src/a/b/c.py")
    assert glob_to_regex("src/*.py").fullmatch("src/a.py")
    assert not glob_to_regex("src/*.py").fullmatch("src/a/b.py")
    assert glob_to_regex("**/test_*.py").fullmatch("test_a.py")
    assert glob_to_regex("**/test_*.py").fullmatch("x/y/test_a.py")
    assert not glob_to_regex("docs/**").fullmatch("src/docs/a.md")
    assert glob_to_regex("a?c.txt").fullmatch("abc.txt")


@requires_git
def test_diff_paths_allows_only_listed_paths(root):
    from trefoil.gitutil import head_commit

    init_git(root)
    start = head_commit(root)
    (root / "src").mkdir()
    (root / "src" / "new.py").write_text("x = 1\n", encoding="utf-8")  # untracked
    (root / "README.md").write_text("changed\n", encoding="utf-8")  # tracked, modified
    inside = gate(root, "- diff_paths: ['src/**', 'README.md']", start_commit=start)
    assert inside.passed and inside.results[0].detail == "2 changed path(s), all allowed"
    outside = gate(root, "- diff_paths: ['src/**']", start_commit=start)
    assert not outside.passed
    assert outside.results[0].detail == "changed outside the allowed paths: README.md"


@requires_git
def test_diff_paths_without_a_base_fails(root):
    init_git(root)
    assert "no base revision" in gate(root, "- diff_paths: ['src/**']").results[0].detail
    bad_base = gate(root, "- diff_paths: {allowed: ['src/**'], base: no-such-branch}")
    assert not bad_base.passed and "git diff against 'no-such-branch' failed" in bad_base.results[0].detail


def test_a_crashing_check_fails_the_gate_instead_of_the_worker(root, monkeypatch):
    import trefoil.gate as gate_module

    def boom(spec, ctx):
        raise RuntimeError("disk on fire")

    monkeypatch.setitem(gate_module._RUNNERS, "file_exists", boom)
    result = gate(root, "- file_exists: a.txt")
    assert not result.passed and result.results[0].detail == "check could not run: RuntimeError: disk on fire"


def test_shell_timeout_terminates_descendants(root, monkeypatch):
    import time
    import psutil
    from trefoil import procs
    observed = []
    terminate = procs.terminate_own_child

    def inspect(child, **kwargs):
        observed.extend(psutil.Process(child.pid).children(recursive=True))
        terminate(child, **kwargs)

    monkeypatch.setattr(procs, "terminate_own_child", inspect)
    command = "ping -n 12 127.0.0.1" if sys.platform == "win32" else "sleep 12; echo done"
    start = time.monotonic()
    result = gate(root, f"- command: {{run: '{command}', timeout_s: 2}}")
    elapsed = time.monotonic() - start
    alive = [p.pid for p in observed if p.is_running() and p.status() != psutil.STATUS_ZOMBIE]
    print(command, round(elapsed, 3), "seconds, children", len(observed), "survivors", alive)
    assert observed and not alive and elapsed < 3
    assert result.failures[0].detail == "timed out after 2s"
