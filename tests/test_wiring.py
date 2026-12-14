"""The v1.1 modules wired into the governor, against a fake pueue: guards, the effort
planner and full power, finished-task handling, routing outcomes and the owner's report.
Nothing real is started, paused, killed or restarted."""

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from trefoil import routing
from trefoil.config import load_config
from trefoil.executors.pueue import ExternalTask
from trefoil.governor import HOLD, RELEASE, SKIP, external_quota_states
from trefoil.hardware.fake import FakeBackend
from trefoil.jobqueue import JobQueue
from trefoil.power import CONFIRM_PHRASE, FullPower
from trefoil.report import ReportSettings
from trefoil.wiring import build_governor, compose_report, folder_listing, quota_hold_until, read_decision_log

from test_governor import FakePueue, iso, reading

TIME_BOX = "TIME BOX: 30 minutes from the run's own start."
FORBIDDEN = ("kill", "pause", "restart", "remove", "reset", "clean", "send")


class LoggingPueue(FakePueue):
    """A fake pueue that also answers ``pueue log ID --json``."""

    def __init__(self, clock, groups=None):
        super().__init__(clock, groups)
        self.logs: dict[int, str] = {}

    def __call__(self, argv, **kwargs):
        args = list(argv[1:])
        if args and args[0] == "log":
            self.calls.append(args)
            task_id = int(args[1])
            output = json.dumps({str(task_id): {"task": {"id": task_id}, "output": self.logs.get(task_id, "")}})
            return SimpleNamespace(returncode=0, stdout=output, stderr="")
        return super().__call__(argv, **kwargs)

    def add(self, task_id, *args, **kwargs):
        super().add(task_id, *args, **kwargs)
        self.tasks[task_id]["created"] = self.clock() - timedelta(hours=1) + timedelta(seconds=task_id)
        self.tasks[task_id]["ended"] = self.clock() - timedelta(minutes=1) if self.tasks[task_id]["status"] == "Done" else None
        return task_id

    def finish(self, task_id, result="Success"):
        self.set(task_id, status="Done", result=result, started=self.tasks[task_id]["started"] or self.clock(),
                 ended=self.clock())

    def status_json(self):
        """Like a real queue, creation and end times stay put from one status call to the next."""
        data = json.loads(super().status_json())
        for key, raw in data["tasks"].items():
            task = self.tasks[int(key)]
            raw["created_at"] = iso(task["created"])
            if "Done" in raw["status"] and task.get("ended"):
                raw["status"]["Done"]["end"] = iso(task["ended"])
        return json.dumps(data)


def write_config(root, extra="", lanes='[lanes.codex]\nmax_parallel = 3\n', groups='agents = "codex"'):
    (root / "trefoil.toml").write_text(f"{lanes}\n[governor.groups]\n{groups}\n\n{extra}", encoding="utf-8")
    return load_config(root)


def task_folder(root, name, brief=None, effort=None, files=()):
    path = root / "work" / name
    path.mkdir(parents=True, exist_ok=True)
    if brief is not None:
        (path / "TASK.md").write_text(brief, encoding="utf-8")
    if effort is not None:
        (path / "EFFORT.txt").write_text(effort + "\n", encoding="utf-8")
    for item in files:
        (path / item).write_text("ok\n", encoding="utf-8")
    return name


def wired(root, clock, pueue, config=None, **kwargs):
    config = config or load_config(root)
    return build_governor(config, backend=FakeBackend(reading()), clock=clock, run=pueue,
                          queue=JobQueue(config.db_path, clock=clock), **kwargs)


@pytest.fixture
def pueue(clock):
    return LoggingPueue(clock)


def released_and_written_only(pueue):
    verbs = {call[0] for call in pueue.calls}
    assert not verbs & set(FORBIDDEN)
    assert verbs <= {"status", "log", "enqueue", "start", "stash", "parallel"}


# -- guards ------------------------------------------------------------------------------------


def test_guards_refuse_hold_and_pass_through_the_governor(root, clock, pueue):
    write_config(root)
    pueue.add(1, folder=task_folder(root, "ok", f"Fix the parser.\n{TIME_BOX}\n", "medium"), root=root)
    pueue.add(2, folder=task_folder(root, "unboxed", "Fix the parser and keep going.\n", "medium"), root=root)
    pueue.add(3, folder=task_folder(root, "fix_r3", f"Polish the door.\n{TIME_BOX}\n", "low"), root=root)
    gov = wired(root, clock, pueue)
    first = gov.tick("run")
    assert first.decision(1).action == RELEASE
    assert first.decision(2).action == SKIP
    assert first.decision(2).reasons[0].startswith("refused by a guard: time-box-missing [refuse]")
    assert first.decision(3).action == HOLD
    assert any("rework-round-budget [needs ROUND_OK.txt in the task folder]" in r for r in first.decision(3).reasons)

    (root / "work" / "fix_r3" / "ROUND_OK.txt").write_text("approved\n", encoding="utf-8")
    clock.advance(seconds=5)
    assert gov.tick("run").decision(3).action == RELEASE
    assert pueue.tasks[2]["status"] == "Stashed"  # refused work is never released
    released_and_written_only(pueue)


def test_the_same_effort_five_times_in_a_row_needs_a_reason(root, clock, pueue):
    write_config(root, lanes='[lanes.codex]\nmax_parallel = 9\n')
    for task_id in range(1, 6):
        pueue.add(task_id, folder=task_folder(root, f"t{task_id}", f"Task {task_id}.\n{TIME_BOX}\n", "high"), root=root)
    result = wired(root, clock, pueue).tick("shadow")
    assert result.decision(4).action != SKIP
    assert result.decision(5).action == SKIP
    assert "effort-streak" in result.decision(5).reasons[0]

    (root / "work" / "t5" / "TASK.md").write_text(
        f"---\nsame_effort_reason: one batch of identical fixes\n---\nTask 5.\n{TIME_BOX}\n", encoding="utf-8")
    assert wired(root, clock, pueue).tick("shadow").decision(5).action != SKIP


def test_a_tier_that_becomes_a_premium_model_needs_the_lane_approval(root, clock, pueue):
    write_config(root, extra='[effort.lanes.codex]\nmodels = { low = "small-model", high = "big-model" }\n'
                             'premium_from = "high"\n')
    pueue.add(1, folder=task_folder(root, "big", f"Design the module.\n{TIME_BOX}\n", "high"), root=root)
    held = wired(root, clock, pueue).tick("shadow").decision(1)
    assert held.action == HOLD
    assert "needs CODEX_OK.txt" in held.reasons[-1] and held.reasons[-1].startswith("lane-model [needs CODEX_OK.txt")
    (root / "work" / "big" / "CODEX_OK.txt").write_text("ok\n", encoding="utf-8")
    assert wired(root, clock, pueue).tick("shadow").decision(1).action == RELEASE


# -- effort: planner and full power -------------------------------------------------------------


EFFORT_TABLE = (
    '[effort]\ndefault = "medium"\n\n[[effort.keywords]]\npattern = "(?i)refactor"\ntier = "high"\n\n'
    '[effort.lanes.codex]\nefforts = ["low", "medium", "high", "xhigh"]\n'
)


def test_the_planner_tier_is_reported_in_shadow_and_written_in_run(root, clock, pueue):
    write_config(root, extra=EFFORT_TABLE)
    pueue.add(1, folder=task_folder(root, "plain", f"Refactor the parser.\n{TIME_BOX}\n"), root=root)
    gov = wired(root, clock, pueue)
    shadow = gov.tick("shadow").decision(1)
    effort_file = root / "work" / "plain" / "EFFORT.txt"
    assert shadow.action == RELEASE and not effort_file.exists()
    assert any(note.startswith("effort high chosen by the planner: default tier medium") for note in shadow.notes)
    assert "shadow mode: EFFORT.txt is not written" in shadow.notes
    assert not [call for call in pueue.calls if call[0] != "status"]

    run = gov.tick("run").decision(1)
    assert run.action == RELEASE and "wrote EFFORT.txt: high" in run.notes
    assert effort_file.read_text(encoding="utf-8") == "high\n"
    reasons = (root / "work" / "plain" / "EFFORT_REASON.txt").read_text(encoding="utf-8")
    assert "brief matches '(?i)refactor': high instead of medium" in reasons
    assert ["enqueue", "1"] in pueue.calls


def test_full_power_and_low_quota_move_the_planner_tier(root, clock, pueue):
    window = '[lanes.codex.quota]\nwindow_minutes = 300\nanchor = "2026-01-05T10:00:00+00:00"\nbudget_minutes = 100\n'
    write_config(root, lanes='[lanes.codex]\nmax_parallel = 3\n' + window, extra=EFFORT_TABLE)
    pueue.add(1, "Running", folder=task_folder(root, "busy", f"Busy.\n{TIME_BOX}\n", "low"),
              started=clock() - timedelta(minutes=95), root=root)
    pueue.add(2, folder=task_folder(root, "plain", f"Refactor the parser.\n{TIME_BOX}\n"), root=root)
    gov = wired(root, clock, pueue)
    decision = gov.tick("shadow").decision(2)
    note = next(note for note in decision.notes if note.startswith("effort "))
    assert note.startswith("effort medium chosen by the planner")
    assert "lane codex has 5% of its quota left" in note and "lowered from high to medium" in note
    assert gov.quota_states()["codex"].used_minutes == pytest.approx(95.0)

    FullPower(root / ".trefoil", clock=clock).start("1h", CONFIRM_PHRASE, who="owner")
    note = next(note for note in gov.tick("shadow").decision(2).notes if note.startswith("effort "))
    assert note.startswith("effort xhigh chosen by the planner: full power until")


# -- finished tasks ---------------------------------------------------------------------------


def test_finished_tasks_are_handled_once_and_old_ones_are_only_marked_seen(root, clock, pueue):
    config = write_config(root)
    pueue.add(1, "Done", folder=task_folder(root, "old", f"Old.\n{TIME_BOX}\n", "low"), result={"Failed": 1}, root=root)
    pueue.logs[1] = "Error: usage limit reached"
    pueue.add(2, "Running", folder=task_folder(root, "now", f"Now.\n{TIME_BOX}\n", "low"), started=clock(), root=root)
    pueue.add(3, folder=task_folder(root, "next", f"Next.\n{TIME_BOX}\n", "low"), root=root)
    gov = wired(root, clock, pueue, config)
    first = gov.tick("run")
    assert first.outcomes == ()  # the old failure is history, not news
    assert first.decision(3).action == RELEASE

    pueue.logs[2] = "working\nERROR: You've hit your usage limit. Try again in 2 hours.\n"
    pueue.finish(2, {"Failed": 1})
    clock.advance(minutes=1)
    second = gov.tick("run")
    [outcome] = second.outcomes
    assert (outcome.task_id, outcome.decision, outcome.failure_class) == (2, "failed", "quota")
    assert outcome.hold_lane_until == clock() + timedelta(minutes=15)
    assert JobQueue(config.db_path, clock=clock).holds()["codex"] == outcome.hold_lane_until
    pueue.add(4, folder=task_folder(root, "later", f"Later.\n{TIME_BOX}\n", "low"), root=root)
    clock.advance(minutes=1)
    third = gov.tick("run")
    assert third.outcomes == ()  # seen once is enough
    assert third.decision(4).action == HOLD
    assert any(reason.startswith("lane codex is out of quota until") for reason in third.decision(4).reasons)

    rows = read_decision_log(root / ".trefoil" / "governor.jsonl")
    outcome_rows = [row for row in rows if row.get("event") == "outcome"]
    assert [(row["task"], row["decision"], row["class"]) for row in outcome_rows] == [(2, "failed", "quota")]
    released_and_written_only(pueue)


def test_shadow_mode_keeps_its_lane_holds_to_itself(root, clock, pueue):
    config = write_config(root)
    pueue.add(1, "Running", folder=task_folder(root, "a", f"A.\n{TIME_BOX}\n", "low"), started=clock(), root=root)
    pueue.add(2, folder=task_folder(root, "b", f"B.\n{TIME_BOX}\n", "low"), root=root)
    gov = wired(root, clock, pueue, config)
    gov.tick("shadow")
    pueue.logs[1] = "429 Too Many Requests: rate limit exceeded"
    pueue.finish(1, {"Failed": 2})
    result = gov.tick("shadow")
    assert result.outcomes[0].failure_class == "quota"
    assert result.decision(2).action == HOLD
    assert result.decision(2).reasons[0].startswith("lane codex is held until")
    assert not config.db_path.exists() or JobQueue(config.db_path, clock=clock).holds() == {}


def test_a_decline_is_recorded_for_routing_with_a_reroute_suggestion(root, clock, pueue):
    pueue.groups["writers"] = {"status": "Running", "parallel_tasks": 1}
    write_config(root, lanes='[lanes.codex]\nmax_parallel = 2\n\n[lanes.claude]\nmax_parallel = 1\n',
                 groups='agents = "codex"\nwriters = "claude"',
                 extra='[routing.categories]\nwriting = ["codex", "claude"]\n')
    brief = f"---\ncategory: writing\ngoal: Write the scene\n---\nWrite the scene.\n{TIME_BOX}\n"
    pueue.add(1, "Running", folder=task_folder(root, "scene", brief, "medium"), started=clock(), root=root)
    gov = wired(root, clock, pueue)
    gov.tick("shadow")
    clock.advance(minutes=5)
    (root / "work" / "scene" / "REPORT.md").write_text(
        "DECLINED (fit): the scene - another lane writes this voice better.\n", encoding="utf-8")
    pueue.finish(1)
    [outcome] = gov.tick("shadow").outcomes
    assert (outcome.decision, outcome.failure_class, outcome.handling) == ("failed", "declined", "reroute")
    assert any(note.startswith("reroute suggestion: lane claude") for note in outcome.notes)
    history = routing.load_history(root / ".trefoil")
    [recorded] = history.outcomes
    assert (recorded.lane, recorded.category, recorded.result, recorded.decline_class) == ("codex", "writing", "declined", "fit")
    assert recorded.card == "work/scene"
    assert pueue.tasks[1]["status"] == "Done"  # nothing was resubmitted or restarted


def test_an_unknown_failure_seen_twice_becomes_a_guard_proposal(root, clock, pueue):
    write_config(root)
    gov = wired(root, clock, pueue)
    gov.tick("shadow")  # first run: nothing finished yet
    for task_id in (1, 2):
        pueue.add(task_id, "Running", folder=task_folder(root, f"u{task_id}", f"U.\n{TIME_BOX}\n", "low"),
                  started=clock(), root=root)
        pueue.logs[task_id] = "zorblax subsystem returned frobnicated state"
        gov.tick("shadow")
        pueue.finish(task_id, {"Failed": 3})
        clock.advance(minutes=1)
        [outcome] = gov.tick("shadow").outcomes
        assert outcome.failure_class == "unknown"
    proposals = sorted((root / ".trefoil" / "proposals").glob("*.toml"))
    assert len(proposals) == 1
    assert outcome.notes == (f"guard proposal {proposals[0].stem} is waiting: trefoil guards accept {proposals[0].stem}",)


def test_a_clean_run_counts_as_passed_for_routing(root, clock, pueue):
    write_config(root)
    pueue.add(1, "Running", folder=task_folder(root, "fine", f"Fine.\n{TIME_BOX}\n", "low"), started=clock(), root=root)
    gov = wired(root, clock, pueue)
    gov.tick("run")
    pueue.finish(1)
    [outcome] = gov.tick("run").outcomes
    assert (outcome.decision, outcome.failure_class, outcome.notes) == ("finished", "ok", ())
    assert routing.load_history(root / ".trefoil").outcomes[0].result == "passed"


def test_explain_governors_write_nothing(root, clock, pueue):
    write_config(root)
    pueue.add(1, folder=task_folder(root, "x", f"X.\n{TIME_BOX}\n", "low"), root=root)
    gov = wired(root, clock, pueue, record=False)
    assert gov.tick("shadow").decision(1).action == RELEASE
    assert not (root / ".trefoil").exists()


# -- quota, report and helpers ---------------------------------------------------------------------


def test_quota_states_and_holds_come_from_the_external_queue(root, clock):
    window = '[lanes.codex.quota]\nwindow_minutes = 60\nanchor = "2026-01-05T11:30:00+00:00"\nbudget_minutes = 50\n'
    config = write_config(root, lanes='[lanes.codex]\nmax_parallel = 3\n' + window)
    now = clock()  # 12:00, inside the window 11:30-12:30
    tasks = [
        ExternalTask(1, "agents", "Done", start=now - timedelta(minutes=60), end=now - timedelta(minutes=10), result="Success"),
        ExternalTask(2, "agents", "Running", start=now - timedelta(minutes=10)),
        ExternalTask(3, "other", "Running", start=now - timedelta(minutes=30)),
        ExternalTask(4, "agents", "Stashed"),
    ]
    [state] = external_quota_states(config, tasks, {"agents": "codex"}, now).values()
    assert state.used_minutes == pytest.approx(30.0) and state.remaining_minutes == pytest.approx(20.0)
    assert quota_hold_until(config, "codex", now) == state.window_end
    assert quota_hold_until(config, "unknown", now) == now + timedelta(minutes=15)


def test_the_report_shows_outcomes_holds_power_and_dated_caps(root, clock, pueue):
    config = write_config(root, extra='[effort.lanes.codex]\nmax_effort = "high"\n'
                                      'max_effort_until = "2026-01-12T00:00:00+00:00"\n')
    pueue.add(1, "Running", folder=task_folder(root, "q", f"Q.\n{TIME_BOX}\n", "low"), started=clock(), root=root)
    pueue.add(2, folder=task_folder(root, "w", f"W.\n{TIME_BOX}\n", "low"), root=root)
    gov = wired(root, clock, pueue, config)
    gov.tick("run")
    pueue.logs[1] = "RESOURCE_EXHAUSTED: quota reached"
    pueue.finish(1, {"Failed": 1})
    gov.tick("run")
    from trefoil.effort import load_rules

    report = compose_report(config, read_decision_log(root / ".trefoil" / "governor.jsonl"), gov.tasks, clock(),
                            settings=gov.settings, report_settings=ReportSettings(), rules=load_rules(root),
                            power=FullPower(root / ".trefoil", clock=clock),
                            lane_holds={lane: until for lane, (until, _) in gov.lane_holds.items()})
    data = report.to_dict()
    assert data["failed_by_class"] == {"quota": ["1"]}
    assert data["modes"][0] == "full power is off"
    assert "lane codex is capped at high until 2026-01-12T00:00:00+00:00" in data["modes"]
    assert any(item.startswith("lane codex holds new starts until") for item in data["modes"])
    assert "## Modes" in report.markdown


def test_folder_listing_is_bounded_and_skips_tool_folders(tmp_path):
    for name in ("a.txt", "sub/b.txt", "sub/deeper/c.txt", ".git/config", "node_modules/x.js"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
    assert folder_listing(tmp_path) == ("a.txt", "sub/b.txt", "sub/deeper/c.txt")
    assert folder_listing(tmp_path, limit=2) == ("a.txt", "sub/b.txt")
    assert folder_listing(tmp_path, depth=1) == ("a.txt",)
