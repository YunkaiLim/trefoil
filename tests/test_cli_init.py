"""`trefoil init --governor`, called in-process with a fake queue, fake hardware and fake agent
CLIs. No test reaches a real queue: the fake answers `pueue status --json` and nothing else."""

import tomllib
from types import SimpleNamespace

from trefoil.adapters import FakeAdapter
from trefoil.cli import EXIT_OK, EXIT_USAGE, Services, main
from trefoil.config import load_config
from trefoil.governor import LOG_FILE, load_governor_settings
from trefoil.hardware import FakeBackend
from trefoil.hardware.base import GpuReading, HardwareReading

from conftest import Capture, ManualClock
from test_onboarding import STATUS

READING = HardwareReading(
    cpu_percent=12.0,
    ram_used_mb=12_288.0,
    ram_total_mb=32_768.0,
    gpus=(GpuReading(index=0, name="Fake GPU", vram_used_mb=1_024.0, vram_total_mb=16_384.0),),
)


class Queue:
    """Answers `pueue status --json` from the fixture; any other pueue call fails the test."""

    def __init__(self, stdout=STATUS, missing=False):
        self.stdout = stdout
        self.missing = missing
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        assert list(argv[1:]) == ["status", "--json"], f"unexpected pueue call {argv}"
        if self.missing:
            raise FileNotFoundError(argv[0])
        return SimpleNamespace(returncode=0, stdout=self.stdout, stderr="")


class Run:
    def __init__(self, root, queue=None, backend=None, answers=None):
        self.root = root
        self.queue = queue or Queue()
        self.backend = backend or (lambda config: FakeBackend(READING))
        self.answers = list(answers) if answers is not None else None
        self.prompts = []

    def ask(self, prompt):
        self.prompts.append(prompt)
        return self.answers.pop(0)

    def __call__(self, *argv):
        capture = Capture()
        services = Services(
            backend=self.backend,
            adapters=lambda config: {"claude": FakeAdapter("claude"), "codex": FakeAdapter("codex"),
                                     "gemini": FakeAdapter("gemini", installed=False)},
            clock=ManualClock(),
            out=capture.out,
            err=capture.err,
            pueue_run=self.queue,
            ask=self.ask,
            interactive=lambda: self.answers is not None,
        )
        code = main(["--project", str(self.root), *argv], services)
        return code, capture.out.getvalue(), capture.err.getvalue()


def test_init_writes_a_config_that_loads_and_maps_only_the_confirmed_groups(root):
    run = Run(root)
    code, out, err = run("init", "--governor", "--map", "codex=codex", "--map", "render-farm=-")
    assert code == EXIT_OK, err
    assert run.queue.calls == [["pueue", "status", "--json"]]
    path = root / "trefoil.toml"
    assert out.splitlines()[0] == f"wrote {path}"
    config = load_config(root)
    settings = load_governor_settings(config)
    assert dict(settings.groups) == {"codex": "codex"}
    assert config.lanes["codex"].max_parallel == 2
    assert config.thresholds.ram_free_mb_min == 4608
    assert config.thresholds.gpu_vram_used_mb_max == 13_824
    assert config.thresholds.cpu_avg_percent_max == 85
    text = path.read_text(encoding="utf-8")
    assert "# codex found at <fake codex>" in text
    assert "# gemini: gemini not found on PATH" in text
    assert '# writers = "claude"  # a guess (2 of its 3 task commands call claude)' in text
    assert "# render-farm: left ungoverned, as you chose" in text
    assert ("queue groups: codex -> codex, default ungoverned, render-farm ungoverned, "
            "writers ungoverned (guess claude left commented)") in out
    assert "agent CLIs: claude found, codex found, gemini not found" in out
    assert "  ram_free_mb_min = 4608: keeps 4.5 GB of the 32 GB free" in out
    assert out.rstrip().endswith("next: trefoil gov shadow --once   (decides and logs; releases nothing)")


def test_shadow_mode_runs_on_the_starter_file_and_releases_nothing(root):
    run = Run(root)
    assert run("init", "--governor", "--map", "codex=codex", "--map", "writers=claude")[0] == EXIT_OK
    code, out, err = run("gov", "shadow", "--once")
    assert code == EXIT_OK, err
    assert all(call[1:] == ["status", "--json"] for call in run.queue.calls)  # shadow only read the queue
    assert "shadow: 4 held" in out  # the four tasks of the governed groups; their folders do not exist here
    assert (root / ".trefoil" / LOG_FILE).is_file()


def test_init_asks_for_each_group_at_a_terminal(root):
    run = Run(root, answers=["", "", "gemini", "-"])  # codex, default, render-farm, writers (sorted)
    code, out, err = run("init", "--governor")
    assert code == EXIT_OK, err
    assert len(run.prompts) == 4
    assert run.prompts[0].startswith("pueue group 'codex': 2 tasks (1 running, 1 stashed), parallel 2.")
    settings = load_governor_settings(load_config(root))
    assert dict(settings.groups) == {"codex": "codex", "render-farm": "gemini"}
    assert load_config(root).lanes["gemini"].max_parallel == 1


def test_map_answers_a_group_before_it_is_asked(root):
    run = Run(root, answers=["-", "-", "-"])
    assert run("init", "--governor", "--map", "writers=claude")[0] == EXIT_OK
    assert not any("'writers'" in prompt for prompt in run.prompts)
    assert dict(load_governor_settings(load_config(root)).groups) == {"writers": "claude"}


def test_an_existing_file_is_never_replaced(root):
    (root / "trefoil.toml").write_text("[lanes.demo]\nadapter = \"fake\"\n", encoding="utf-8")
    code, out, err = Run(root)("init", "--governor")
    assert code == EXIT_USAGE
    assert "already exists and is never replaced" in err
    assert (root / "trefoil.toml").read_text(encoding="utf-8") == "[lanes.demo]\nadapter = \"fake\"\n"


def test_a_broken_existing_file_still_gets_a_clear_answer(root):
    (root / "trefoil.toml").write_text("[lanes\n", encoding="utf-8")
    code, _, err = Run(root)("init", "--governor")
    assert code == EXIT_USAGE
    assert "already exists and is never replaced" in err
    code, out, _ = Run(root)("init", "--governor", "--output", "-")
    assert code == EXIT_OK


def test_output_dash_prints_only_toml_on_stdout(root):
    code, out, err = Run(root)("init", "--governor", "--map", "codex=codex", "--output", "-")
    assert code == EXIT_OK
    assert tomllib.loads(out)["governor"]["groups"] == {"codex": "codex"}
    assert "next: trefoil gov shadow --once" in err
    assert not (root / "trefoil.toml").exists()


def test_output_file_elsewhere(root):
    target = root / "drafts" / "governor.toml"
    code, out, _ = Run(root)("init", "--governor", "--output", str(target))
    assert code == EXIT_OK
    assert target.is_file()
    assert not (root / "trefoil.toml").exists()


def test_without_a_queue_the_file_is_still_written(root):
    run = Run(root, queue=Queue(missing=True))
    code, out, err = run("init", "--governor", "--pueue", "/opt/pueue/bin/pueue")
    assert code == EXIT_OK, err
    text = (root / "trefoil.toml").read_text(encoding="utf-8")
    assert "# pueue status could not be read: /opt/pueue/bin/pueue not found" in text
    assert 'pueue_exe = "/opt/pueue/bin/pueue"' in text
    assert "no group is governed yet" in out
    assert load_governor_settings(load_config(root)).pueue_exe == "/opt/pueue/bin/pueue"


def test_a_failed_hardware_reading_leaves_ram_and_vram_unchecked(root):
    def broken(config):
        raise RuntimeError("no RAM reading here")

    code, out, err = Run(root, backend=broken)("init", "--governor")
    assert code == EXIT_OK, err
    config = load_config(root)
    assert config.thresholds.ram_free_mb_min == 0
    assert config.thresholds.ram_percent == 90.0
    assert "hardware: hardware could not be read: RuntimeError: no RAM reading here" in out


def test_init_needs_governor_and_valid_maps(root):
    code, _, err = Run(root)("init")
    assert code == EXIT_USAGE
    assert "only `trefoil init --governor` is available" in err
    code, _, err = Run(root)("init", "--governor", "--map", "codex=robot")
    assert code == EXIT_USAGE
    assert "the lane must be one of claude, codex, gemini" in err
    assert not (root / "trefoil.toml").exists()
