"""CLI adapters are exercised against stub programs written by the tests.
The real vendor CLIs are never started."""

import json
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from trefoil.adapters import ClaudeAdapter, CodexAdapter, FakeAdapter, GeminiAdapter, RunRequest, build_adapters
from trefoil.adapters.cli import CliAdapter

from conftest import make_config


def request(root, tmp_path, **kwargs):
    return RunRequest(prompt=kwargs.pop("prompt", "Say hi"), cwd=root, job_dir=tmp_path / "job", **kwargs)


def stub(tmp_path, source):
    """A stand-in 'CLI': a Python script run by the current interpreter."""
    script = tmp_path / "stub_cli.py"
    script.write_text(source, encoding="utf-8")
    return [sys.executable, str(script)]


def found(name):
    return name


# -- command lines -----------------------------------------------------------


def test_default_command_lines(root, tmp_path):
    plain = request(root, tmp_path)
    tuned = request(root, tmp_path, max_turns=12, model="model-x")
    assert ClaudeAdapter().build_argv(plain) == ["claude", "-p", "--output-format", "json"]
    assert ClaudeAdapter().build_argv(tuned) == [
        "claude", "-p", "--output-format", "json", "--max-turns", "12", "--model", "model-x",
    ]
    assert CodexAdapter().build_argv(plain) == ["codex", "exec", "--sandbox", "workspace-write", "--skip-git-repo-check", "-"]
    assert CodexAdapter().build_argv(tuned) == ["codex", "exec", "--sandbox", "workspace-write", "--skip-git-repo-check", "--model", "model-x", "-"]
    assert GeminiAdapter().build_argv(plain) == ["gemini"]
    assert GeminiAdapter().build_argv(tuned) == ["gemini", "--model", "model-x"]


def test_the_prompt_never_appears_on_the_command_line(root, tmp_path):
    secret_prompt = request(root, tmp_path, prompt="PROMPT-TEXT & more | text")
    for adapter in (ClaudeAdapter(), CodexAdapter(), GeminiAdapter()):
        assert not any("PROMPT-TEXT" in part for part in adapter.build_argv(secret_prompt))


def test_a_configured_command_keeps_model_before_stdin(root, tmp_path):
    adapter = CodexAdapter(command=["codex", "exec", "--full-auto", "-"])
    assert adapter.build_argv(request(root, tmp_path, model="model-x")) == ["codex", "exec", "--full-auto", "--sandbox", "workspace-write", "--skip-git-repo-check", "--model", "model-x", "-"]


def test_find_reports_whether_the_cli_is_installed():
    assert ClaudeAdapter(which=lambda name: None).find() is None
    assert ClaudeAdapter(which=lambda name: f"/opt/bin/{name}").find() == "/opt/bin/claude"
    assert GeminiAdapter(command=["agy", "run"], which=lambda name: f"/opt/bin/{name}").find() == "/opt/bin/agy"


def test_build_adapters_makes_one_per_lane(root):
    config = make_config(root, lanes={"local": {"adapter": "fake"}, "codex": {"command": ["codex", "exec", "-"]}})
    adapters = build_adapters(config)
    assert sorted(adapters) == ["claude", "codex", "gemini", "local"]
    assert isinstance(adapters["claude"], ClaudeAdapter) and isinstance(adapters["local"], FakeAdapter)
    assert adapters["codex"].command == ("codex", "exec", "-")


# -- running a process ---------------------------------------------------------


def test_run_passes_the_prompt_on_stdin_and_captures_output(root, tmp_path):
    # the stub speaks UTF-8 bytes, as the real CLIs do, whatever the console code page is
    command = stub(
        tmp_path,
        "import sys\n"
        "text = sys.stdin.buffer.read().decode('utf-8')\n"
        "sys.stdout.buffer.write(('got:' + text).encode('utf-8'))\n"
        "print('warn', file=sys.stderr)\n",
    )
    spawned = []
    result = CliAdapter(command=command, which=found).run(request(root, tmp_path, prompt="héllo wörld"), on_spawn=spawned.append)
    assert result.ok and result.exit_code == 0
    assert result.final_text == "got:héllo wörld"
    assert len(spawned) == 1
    assert (tmp_path / "job" / "stdout.txt").read_text(encoding="utf-8").strip() == "got:héllo wörld"
    assert (tmp_path / "job" / "stderr.txt").read_text(encoding="utf-8").strip() == "warn"


def test_run_uses_the_working_directory(root, tmp_path):
    command = stub(tmp_path, "import os\nprint(os.getcwd())\n")
    result = CliAdapter(command=command, which=found).run(request(root, tmp_path))
    assert Path(result.final_text).samefile(root)


def test_a_large_prompt_does_not_deadlock(root, tmp_path):
    command = stub(tmp_path, "import sys\nprint(len(sys.stdin.read()))\n")
    result = CliAdapter(command=command, which=found).run(request(root, tmp_path, prompt="x" * 2_000_000, timeout_s=30))
    assert result.final_text == "2000000"


def test_a_program_that_ignores_stdin_still_finishes(root, tmp_path):
    command = stub(tmp_path, "print('done')\n")
    result = CliAdapter(command=command, which=found).run(request(root, tmp_path, prompt="x" * 2_000_000, timeout_s=30))
    assert result.ok and result.final_text == "done"


def test_nonzero_exit_is_an_error_with_the_stderr_tail(root, tmp_path):
    command = stub(tmp_path, "import sys\nprint('not logged in', file=sys.stderr)\nsys.exit(4)\n")
    result = CodexAdapter(command=command, which=found).run(request(root, tmp_path))
    assert not result.ok and result.exit_code == 4
    assert result.error == "codex CLI exited with code 4: not logged in"


def test_missing_cli_is_reported_not_raised(root, tmp_path):
    result = GeminiAdapter(which=lambda name: None).run(request(root, tmp_path))
    assert not result.ok and result.exit_code is None
    assert result.error == "gemini CLI not found on PATH (looked for 'gemini')"


def test_timeout_stops_the_process_trefoil_started(root, tmp_path):
    command = stub(tmp_path, "import time\nprint('started', flush=True)\ntime.sleep(60)\n")
    spawned = []
    began = time.monotonic()
    result = CliAdapter(command=command, which=found).run(request(root, tmp_path, timeout_s=0.5), on_spawn=spawned.append)
    assert time.monotonic() - began < 20
    assert result.timed_out and not result.ok
    assert "timed out after" in result.error
    assert not psutil.pid_exists(spawned[0]) or psutil.Process(spawned[0]).status() == psutil.STATUS_ZOMBIE


def test_timeout_also_stops_grandchildren(root, tmp_path):
    pid_file = tmp_path / "grandchild.pid"
    source = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open(r'{pid_file}', 'w').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    result = CliAdapter(command=stub(tmp_path, source), which=found).run(request(root, tmp_path, timeout_s=1.5))
    assert result.timed_out
    grandchild = int(pid_file.read_text())
    deadline = time.monotonic() + 10
    while psutil.pid_exists(grandchild) and psutil.Process(grandchild).status() != psutil.STATUS_ZOMBIE:
        assert time.monotonic() < deadline, "grandchild process survived the timeout"
        time.sleep(0.05)


def test_cancel_stops_the_run(root, tmp_path):
    command = stub(tmp_path, "import time\ntime.sleep(60)\n")
    cancel = threading.Event()
    threading.Timer(0.4, cancel.set).start()
    result = CliAdapter(command=command, which=found).run(request(root, tmp_path, cancel=cancel))
    assert result.cancelled and not result.ok


# -- reading the final answer ---------------------------------------------------


def test_claude_final_text_comes_from_the_json_result(root, tmp_path):
    payload = json.dumps({"type": "result", "result": "All done.\n", "num_turns": 3})
    command = stub(tmp_path, f"print({payload!r})\n")
    result = ClaudeAdapter(command=command, which=found).run(request(root, tmp_path))
    assert result.final_text == "All done."
    assert ClaudeAdapter().extract_final_text("plain text, not JSON\n") == "plain text, not JSON"
    assert ClaudeAdapter().extract_final_text('["unexpected"]') == '["unexpected"]'


def test_no_adapter_reads_usage_in_v1():
    for adapter in (ClaudeAdapter(), CodexAdapter(), GeminiAdapter()):
        assert adapter.read_usage() is None


# -- the fake -------------------------------------------------------------------


def test_fake_adapter_runs_a_callable_and_records_requests(root, tmp_path):
    def behavior(req):
        (req.cwd / "out.txt").write_text("made by the fake agent", encoding="utf-8")
        return "finished"

    fake = FakeAdapter("claude", behavior)
    result = fake.run(request(root, tmp_path))
    assert result.ok and result.final_text == "finished"
    assert (root / "out.txt").exists() and len(fake.requests) == 1
    assert fake.find() == "<fake claude>"


def test_fake_adapter_can_be_uninstalled(root, tmp_path):
    fake = FakeAdapter("codex", installed=False)
    assert fake.find() is None
    assert not fake.run(request(root, tmp_path)).ok


@pytest.mark.parametrize("adapter_class", [ClaudeAdapter, CodexAdapter, GeminiAdapter])
def test_vendor_adapters_share_the_cli_machinery(adapter_class):
    assert issubclass(adapter_class, CliAdapter)


def test_overridden_model_matches_outcome(root, tmp_path):
    from trefoil.hardware import FakeBackend
    from trefoil.hardware.fake import IDLE
    from trefoil.jobqueue import JobQueue
    from trefoil.outcomes import list_outcomes
    from trefoil.runner import Worker
    from conftest import make_card
    command = stub(tmp_path, 'import json,sys; open("out.txt","w").write(json.dumps(sys.argv[1:]))')
    cfg = make_config(root, lanes={"claude": {"command": command, "model": "opus",
                      "permission_mode": "plan", "extra_args": ["-p"]}})
    adapters = build_adapters(cfg)
    queue = JobQueue(cfg.db_path)
    queue.submit(make_card(extra="quota: {max_turns: 3}"), role="r")
    assert Worker(cfg, queue, FakeBackend(IDLE), adapters).run().all_done
    argv = json.loads((root / "out.txt").read_text())
    assert argv == ["-p", "--permission-mode", "plan", "--max-turns", "3", "--model", "opus"]
    assert list_outcomes(cfg.db_path)[0].model == argv[-1]


def test_codex_scratch_and_git_flags(root, tmp_path):
    from conftest import init_git
    init_git(root)
    adapter = CodexAdapter(sandbox="read-only")
    assert adapter.build_argv(request(root, tmp_path)) == ["codex", "exec", "--sandbox", "read-only", "-"]
    assert "--skip-git-repo-check" in adapter.build_argv(request(root, tmp_path, canary=True))


def test_codex_reports_model_and_usage(root, tmp_path):
    from trefoil.hardware import FakeBackend
    from trefoil.hardware.fake import IDLE
    from trefoil.jobqueue import JobQueue
    from trefoil.outcomes import list_outcomes
    from trefoil.runner import Worker
    from conftest import make_card
    command = stub(tmp_path, 'import sys; print("model: example\\ntokens used\\n10,849", file=sys.stderr)')
    cfg = make_config(root, lanes={"codex": {"command": command}})
    queue = JobQueue(cfg.db_path)
    queue.submit(make_card(lane="codex"), role="r")
    Worker(cfg, queue, FakeBackend(IDLE), build_adapters(cfg)).run()
    record, = list_outcomes(cfg.db_path)
    assert (record.model, record.tokens_used) == ("example", 10849)
    assert CodexAdapter().usage_metadata('{"usage":{"input_tokens":4,"output_tokens":3}}', "") == ("", 7)
