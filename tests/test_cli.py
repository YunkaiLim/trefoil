"""The command line, called in-process with fake hardware and fake agents."""

import json

import pytest

from trefoil.adapters import FakeAdapter
from trefoil.cli import EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE, Services, main
from trefoil.hardware import FakeBackend, GpuReading, HardwareReading

from conftest import Capture, card_text

READING = HardwareReading(
    cpu_percent=12.0,
    ram_used_mb=8192.0,
    ram_total_mb=32768.0,
    gpus=(GpuReading(0, "NVIDIA GeForce RTX 4090", 2048.0, 24564.0, temperature_c=41.0, power_w=55.0),),
)


def write_evidence(request):
    (request.cwd / "out.txt").write_text("evidence", encoding="utf-8")
    return "done"


class Cli:
    """Runs ``trefoil`` against one project folder and captures what it prints."""

    def __init__(self, root, adapters=None, reading=READING):
        self.root = root
        self.adapters = adapters or {
            "claude": FakeAdapter("claude", write_evidence),
            "codex": FakeAdapter("codex", write_evidence, installed=False),
            "gemini": FakeAdapter("gemini", write_evidence),
        }
        self.reading = reading

    def __call__(self, *argv):
        capture = Capture()
        services = Services(
            backend=lambda config: FakeBackend(self.reading),
            adapters=lambda config: self.adapters,
            out=capture.out,
            err=capture.err,
        )
        code = main(["--project", str(self.root), *argv], services)
        return code, capture.out.getvalue(), capture.err.getvalue()

    def card(self, name="card.md", **fields):
        path = self.root / name
        path.write_text(card_text(**fields), encoding="utf-8")
        return str(path)


@pytest.fixture
def cli(root):
    return Cli(root)


# -- doctor ------------------------------------------------------------------------


def test_doctor_shows_gpu_cpu_ram_and_which_agent_clis_were_found(cli):
    code, out, err = cli("doctor")
    assert code == EXIT_OK and err == ""
    assert "CPU: 12%" in out
    assert "RAM: 8.0 / 32.0 GB (25%)" in out
    assert "GPU 0: NVIDIA GeForce RTX 4090  VRAM 2.0 / 24.0 GB (8%)  41 C  55 W" in out
    assert "claude  found      <fake claude>" in out
    assert "codex   not found  (looked for 'codex' on PATH)" in out
    assert "gemini  found      <fake gemini>" in out
    assert "Queue:    empty" in out


def test_doctor_works_without_a_gpu(root):
    no_gpu = HardwareReading(3.0, 2048.0, 16384.0, gpus=(), gpu_note="NVML not available")
    code, out, _ = Cli(root, reading=no_gpu)("doctor")
    assert code == EXIT_OK
    assert "GPU: none detected (NVML not available)" in out


def test_doctor_warns_when_a_threshold_is_crossed(root):
    hot = HardwareReading(3.0, 2048.0, 16384.0, gpus=(GpuReading(0, "GPU", 1000.0, 24000.0, temperature_c=91.0),))
    _, out, _ = Cli(root, reading=hot)("doctor")
    assert "WARNING: GPU 0 at 91 C is over the 85 C threshold" in out


def test_doctor_json_is_machine_readable(cli):
    code, out, _ = cli("doctor", "--json")
    report = json.loads(out)
    assert code == EXIT_OK
    assert report["hardware"]["cpu_percent"] == 12.0
    assert report["hardware"]["gpus"][0]["name"] == "NVIDIA GeForce RTX 4090"
    assert {item["lane"]: item["found"] for item in report["agent_clis"] if item["lane"] != "agy"} == {"claude": True, "codex": False, "gemini": True}


# -- submit --------------------------------------------------------------------------


def test_submit_queues_a_valid_card(cli):
    code, out, err = cli("submit", cli.card(goal="Write the report", resource_class="gpu-heavy"))
    assert code == EXIT_OK and err == ""
    assert out.startswith("queued ") and out.rstrip().endswith("gpu-heavy  claude  Write the report")


def test_submit_rejects_an_invalid_card_and_says_what_is_wrong(cli, root):
    bad = root / "bad.md"
    bad.write_text("---\ngoal: No checks\nlane: claude\nresource_class: light\n---\n", encoding="utf-8")
    code, out, err = cli("submit", str(bad))
    assert code == EXIT_USAGE and out == ""
    assert "not a valid task card" in err and "done_when" in err and "nothing was queued" in err


def test_submit_rejects_an_unknown_lane(cli):
    code, _, err = cli("submit", cli.card(lane="mystery"))
    assert code == EXIT_USAGE
    assert "unknown lane 'mystery' (configured lanes: claude, codex, gemini)" in err


def test_submit_queues_nothing_when_any_card_is_invalid(cli, root):
    good = cli.card("good.md")
    missing = str(root / "missing.md")
    code, _, err = cli("submit", good, missing)
    assert code == EXIT_USAGE and "nothing was queued" in err
    assert "The queue is empty" in cli("status")[1]


# -- status and run ---------------------------------------------------------------------


def test_status_run_status_walks_a_job_from_queued_to_done(cli):
    cli("submit", cli.card(goal="Make out.txt"))
    _, before, _ = cli("status")
    assert "queued" in before and "waiting for `trefoil run`" in before
    code, out, _ = cli("run")
    assert code == EXIT_OK and "Finished: 1 done" in out
    _, after, _ = cli("status")
    assert "done" in after and "all 1 checks passed" in after
    assert "Running: gpu-heavy 0/1" in after


def test_run_exits_nonzero_and_status_explains_when_evidence_is_missing(cli):
    cli("submit", cli.card(goal="Claim only", done_when="- file_exists: never.txt"))
    code, out, _ = cli("run")
    assert code == EXIT_PROBLEMS and "Finished: 1 needs-work" in out
    _, status, _ = cli("status")
    assert "needs-work" in status
    assert "1 of 1 checks failed: file exists and is not empty: never.txt (missing: never.txt)" in status


def test_run_reports_a_job_whose_cli_is_missing(cli):
    cli("submit", cli.card(lane="codex"))
    code, _, _ = cli("run")
    assert code == EXIT_PROBLEMS
    assert "codex CLI not found on PATH" in cli("status")[1]


def test_run_with_an_empty_queue_says_so(cli):
    code, out, _ = cli("run")
    assert code == EXIT_OK and "Nothing to run" in out


def test_run_says_why_a_job_is_still_queued(root):
    hot = HardwareReading(3.0, 2048.0, 16384.0, gpus=(GpuReading(0, "GPU", 1000.0, 24000.0, temperature_c=91.0),))
    cli = Cli(root, reading=hot)
    cli("submit", cli.card(resource_class="gpu-heavy"))
    code, out, _ = cli("run")
    assert code == 3
    assert "still queued" in out and "GPU 0 at 91 C is over the 85 C threshold" in out
    assert "held: GPU 0 at 91 C" in cli("status")[1]


def test_run_max_jobs_must_be_positive(cli):
    code, _, err = cli("run", "--max-jobs", "0")
    assert code == EXIT_USAGE and "--max-jobs must be 1 or more" in err


def test_status_json_lists_jobs_and_limits(cli):
    cli("submit", cli.card(goal="First"), cli.card("second.md", goal="Second"))
    cli("run", "--max-jobs", "1")
    code, out, _ = cli("status", "--json")
    data = json.loads(out)
    assert code == EXIT_OK
    assert [(job["goal"], job["state"]) for job in data["jobs"]] == [("First", "done"), ("Second", "queued")]
    assert data["jobs"][0]["evidence"][0]["passed"] is True
    assert data["limits"]["gpu-heavy"] == {"running": 0, "limit": 1}


# -- configuration and usage errors ---------------------------------------------------------


def test_a_broken_config_file_is_reported_not_raised(cli, root):
    (root / "trefoil.toml").write_text("[limits]\ngpu-heavy = 0\nwarp = 3\n", encoding="utf-8")
    code, _, err = cli("status")
    assert code == EXIT_USAGE and "configuration problems" in err


def test_unknown_command_is_a_usage_error(cli):
    assert cli("launch")[0] == EXIT_USAGE


def test_version_flag(cli, capsys):
    assert cli("--version")[0] == EXIT_OK
    assert capsys.readouterr().out.startswith("trefoil ")


@pytest.mark.parametrize("encoding", ["utf-16", "utf-8-sig", "utf-8", "gbk"])
def test_card_encodings(cli, encoding):
    path = cli.root / ("u16.md" if encoding == "utf-16" else encoding + ".md")
    path.write_bytes(card_text(goal="中文").encode(encoding))
    code, out, err = cli("submit", str(path))
    if encoding == "gbk":
        assert code == 2 and "card must be UTF-8 (re-save as UTF-8)" in err
    else:
        assert code == 0 and "queued" in out.lower()


def test_e4_ignore_waits_for_approval_and_disabled_lane_stays_idle(cli, root):
    conf = root / "trefoil.toml"
    conf.write_text("[lanes.claude]\nrequires_approval=true\n")
    cli("submit", cli.card(extra="quota: {window_policy: ignore}"))
    job, = json.loads(cli("status", "--json")[1])["jobs"]
    assert job["state"] == "awaiting-approval"
    assert "trefoil approve" in cli("run")[1] and not cli.adapters["claude"].requests
    assert cli("approve", job["id"])[0] == 0
    assert cli("approve", job["id"])[0] == 2
    conf.write_text("[lanes.claude]\nenabled=false\n")
    assert "disabled" in cli("run")[1] and not cli.adapters["claude"].requests
    conf.write_text("[lanes.claude]\nrequires_approval=true\n")
    assert "1 done" in cli("run")[1]


def test_cancel_retry_priority_and_quota(cli, root):
    (root / "trefoil.toml").write_text("[lanes.claude.quota]\nwindow_minutes=300\n"
        "budget_minutes=60\nanchor=2026-01-01T00:00:00Z\n")
    cli("submit", cli.card(), cli.card("high.md", extra="priority: 3"))
    low, high = json.loads(cli("status", "--json")[1])["jobs"]
    assert cli("cancel", high["id"])[0] == 0
    assert cli("retry", high["id"])[0] == 0
    assert cli("retry", high["id"])[0] == 2
    code, log, _ = cli("run", "--max-jobs", "1")
    assert code == 0 and high["id"] in log.splitlines()[0]
    assert all(line.startswith("[") and "+00:00]" in line for line in log.splitlines())
    assert "min left (resets" in cli("status")[1]
    assert "claude" in json.loads(cli("status", "--json")[1])["quotas"]
    assert "one lane" in cli("submit", cli.card(lane="[claude, codex]"))[2]


def test_input_safety(cli, root):
    for value in ("23:30", "23:30.0", ".nan", ".inf", "'23:30'"):
        code, _, err = cli("submit", cli.card(extra="quota: {max_minutes: " + value + "}"))
        assert code == 2 and "max_minutes" in err
    assert "dragon" in cli("submit", cli.card(resource_class="dragon"))[2]
    assert "directory" in cli("submit", str(root))[2]
    assert "identical card" in cli("submit", cli.card(), cli.card("copy.md"))[2]
    (root / "trefoil.toml").write_text("[hardware.thresholds]\ncpu_percent=500")
    assert "between 0 and 100" in cli("status")[2]


def test_project_requires_explicit_init(root):
    typo = root / "typo"
    assert Cli(typo)("status")[0] == 2 and not typo.exists()
    assert Cli(typo)("--init", "status")[0] == 0 and typo.is_dir()


def test_doctor_finds_agy_despite_bad_config(cli, root, monkeypatch):
    monkeypatch.setattr("trefoil.doctor.shutil.which", lambda name: "/stub/agy")
    (root / "trefoil.toml").write_text("[invalid")
    code, out, err = cli("doctor")
    assert code == 2 and "configuration problems" in err
    assert "Hardware" in out and "Agent CLIs" in out and "/stub/agy" in out
    assert "[lanes.agy]" in out and "unverified flags" in out


def test_doctor_leaves_out_the_antigravity_hint_when_a_lane_already_runs_it(root):
    for command in ('["agy"]', '["wsl", "-e", "agy"]', '["C:/tools/agy.exe"]', '["agy.cmd"]', '["C:/tools/agy.bat"]'):
        (root / "trefoil.toml").write_text(f'[lanes.gemini]\ncommand = {command}\n', encoding="utf-8")
        code, out, _ = Cli(root)("doctor")
        assert code == EXIT_OK and "[lanes.agy]" not in out and "Optional Antigravity lane" not in out, command
    (root / "trefoil.toml").write_text('[lanes.gemini]\ncommand = ["agyx"]\n', encoding="utf-8")
    assert "Optional Antigravity lane" in Cli(root)("doctor")[1]


def test_doctor_checks_the_extension_tables_and_exits_2(root):
    """Audit 2 (e): a broken [governor] or [report] used to be hidden and doctor exited 0."""
    (root / "trefoil.toml").write_text(
        '[lanes.codex]\nmax_parallel = 3\n[governor]\nunknown_typo = 123\n[governor.groups]\ncodex = "codex"\n'
        "[report]\ndanger_ram_free_mb = -500\n", encoding="utf-8")
    capture_cli = Cli(root)
    code, out, err = capture_cli("doctor")
    assert code == EXIT_USAGE
    assert "Governor (governed groups: codex)" in out and "not checked: [governor] has configuration problems" in out
    assert "configuration problems" in err and "unknown_typo" in err and "danger_ram_free_mb" in err
    data = json.loads(capture_cli("doctor", "--json")[1])
    assert any("unknown_typo" in problem for problem in data["config_errors"])
    assert data["governor"]["config_error"]


@pytest.mark.parametrize("table, word", [
    ('[guards]\ndisabled = "time-box-missing"\n', "[guards]"),
    ("[effort]\ndefault = \"enormous\"\n", "enormous"),
    ("[power]\nmax_hours = -1\n", "max_hours"),
    ("[resources.slots]\ngpu-heavy = \"two\"\n", "gpu-heavy"),
    ("[skills]\npaths = 3\n", "[skills]"),
])
def test_doctor_names_a_problem_in_any_extension_table(root, table, word):
    (root / "trefoil.toml").write_text("[lanes.codex]\n" + table, encoding="utf-8")
    code, _, err = Cli(root)("doctor")
    assert code == EXIT_USAGE and word in err, err


def test_doctor_exits_0_on_a_valid_extension_config(root):
    (root / "trefoil.toml").write_text("[lanes.codex]\nmax_parallel = 2\n[report]\ndanger_ram_free_mb = 6000\n"
                                       "[effort]\ndefault = \"medium\"\n", encoding="utf-8")
    code, _, err = Cli(root)("doctor")
    assert code == EXIT_OK and err == ""


def test_readme_offline_example(root):
    from pathlib import Path
    text = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
    for body, name in zip(text.split("@'\n")[1:], ["trefoil.toml", "first.md"]):
        (root / name).write_text(body.split("\n'@")[0], encoding="ascii")
    cli = Cli(root, adapters={"demo": FakeAdapter("demo")})
    assert cli("doctor")[0] == 0
    assert cli("submit", str(root / "first.md"))[0] == 0
    assert "1 done" in cli("run")[1]
    assert "all 1 checks passed" in cli("status")[1]


def test_orphan_slot_then_gate_without_launch(cli, root, monkeypatch):
    from trefoil.jobqueue import JobQueue, Verdict
    from trefoil.procs import ProcessIdentity
    cli("submit", cli.card())
    queue = JobQueue(root / ".trefoil/state.sqlite")
    dead = ProcessIdentity(999999, 0)
    child = ProcessIdentity(999998, 0)
    job = queue.claim_next(lambda *_: Verdict(True), dead)
    queue.set_child(job.id, child)
    monkeypatch.setattr("trefoil.runner.is_alive", lambda p: p == child)
    assert "1 job still running as an orphan" in cli("run")[1]
    (root / "out.txt").write_text("orphan completed")
    monkeypatch.setattr("trefoil.runner.is_alive", lambda p: False)
    assert "1 done" in cli("run")[1]
    assert queue.get(job.id).attempts == 1 and not cli.adapters["claude"].requests
    assert queue.get(job.id).evidence[0]["passed"]
