"""The v1.1 modules wired into the governor, against a fake pueue: guards, the effort
planner and full power, finished-task handling, routing outcomes and the owner's report.
Nothing real is started, paused, killed or restarted."""

import json
import os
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


def on_clock(clock, *paths):
    """Give files the test clock's time, as if the run of the fake queue wrote them now: a run's
    files count only when they were written inside its own time window (D74)."""
    stamp = clock().timestamp()
    for path in paths:
        os.utime(path, (stamp, stamp))
    return paths[0] if len(paths) == 1 else paths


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


PARKED_RULE = """
[[guards.rules]]
name = "parked-by-lead"
incident = "a task the lead parked for another worker was picked by the scheduler"
action = "hold"
when.files_present = ["HELD_*.txt"]
examples.pass = [{ files = ["TASK.md"] }]
examples.fail = [{ files = ["TASK.md", "HELD_other-worker.txt"] }]
"""


def test_a_lead_parks_one_task_with_a_held_file_and_a_project_guard(root, clock, pueue):
    write_config(root, extra=PARKED_RULE)
    pueue.add(1, folder=task_folder(root, "parked", f"Fix the parser.\n{TIME_BOX}\n", "medium",
                                    files=["HELD_other-worker.txt"]), root=root)
    pueue.add(2, folder=task_folder(root, "next", f"Fix the docs.\n{TIME_BOX}\n", "medium"), root=root)
    gov = wired(root, clock, pueue)
    first = gov.tick("run")
    assert first.decision(1).action == HOLD
    assert any("parked-by-lead" in reason for reason in first.decision(1).reasons)
    assert first.decision(2).action == RELEASE  # the parked task takes nobody's turn
    (root / "work" / "parked" / "HELD_other-worker.txt").unlink()
    clock.advance(seconds=5)
    assert gov.tick("run").decision(1).action == RELEASE


def release_one_per_tick(gov, pueue, clock, ticks):
    released = []
    for _ in range(ticks):
        released += gov.tick("run").released
        pueue.schedule()
        clock.advance(seconds=30)
    return released


def test_the_fifth_release_in_a_row_at_one_effort_on_a_lane_needs_a_reason(root, clock):
    pueue = LoggingPueue(clock, groups={"agents": 9})
    write_config(root, lanes='[lanes.codex]\nmax_parallel = 9\n')
    for task_id in range(1, 8):
        pueue.add(task_id, folder=task_folder(root, f"t{task_id}", f"Task {task_id}.\n{TIME_BOX}\n", "high"), root=root)
    gov = wired(root, clock, pueue)
    assert release_one_per_tick(gov, pueue, clock, 4) == [1, 2, 3, 4]
    rows = [row for row in read_decision_log(root / ".trefoil" / "governor.jsonl") if row.get("decision") == RELEASE]
    assert [(row["task"], row["effort"]) for row in rows] == [(1, "high"), (2, "high"), (3, "high"), (4, "high")]
    fifth = gov.tick("run").decision(5)
    assert fifth.action == SKIP and fifth.reasons[0].startswith("refused by a guard: effort-streak [refuse]")
    assert "5 releases on lane codex in a row at effort high within 30 min, this one included" in fifth.reasons[0]
    assert wired(root, clock, pueue).tick("run").decision(5).action == SKIP  # the log survives a restart

    (root / "work" / "t5" / "SAME_EFFORT_OK.txt").write_text("one batch of identical fixes\n", encoding="utf-8")
    (root / "work" / "t6" / "TASK.md").write_text(
        f"---\nsame_effort_reason: one batch of identical fixes\n---\nTask 6.\n{TIME_BOX}\n", encoding="utf-8")
    assert release_one_per_tick(gov, pueue, clock, 3) == [5, 6]
    assert gov.tick("run").decision(7).action == SKIP  # no reason of its own
    clock.advance(minutes=31)
    assert gov.tick("run").released == (7,)  # the run fell out of the window


def test_tasks_queued_long_ago_and_finished_folders_do_not_make_a_streak(root, clock, pueue):
    """The first shadow run refused every task with "7 submissions in a row at effort high":
    the streak was counted from finished tasks' folders at the tasks' old submission times."""
    write_config(root, lanes='[lanes.codex]\nmax_parallel = 9\n')
    for task_id in range(1, 8):
        pueue.add(task_id, "Done", folder=task_folder(root, f"old{task_id}", f"Old {task_id}.\n{TIME_BOX}\n", "high"),
                  root=root)
    pueue.add(8, folder=task_folder(root, "new", f"New.\n{TIME_BOX}\n", "high"), root=root)
    assert wired(root, clock, pueue).tick("shadow").decision(8).action == RELEASE
    for setting in ("submit", "off"):  # the owner's submit tool enforces it, or nothing does
        write_config(root, lanes='[lanes.codex]\nmax_parallel = 9\n', extra=f'[guards]\neffort_streak_at = "{setting}"\n')
        assert wired(root, clock, pueue).tick("shadow").decision(8).action == RELEASE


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
    assert outcome.hold_lane_until == pueue.tasks[2]["ended"] + timedelta(hours=2)  # vendor clock, from its end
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
    gov.tick("run")
    clock.advance(minutes=5)
    (root / "work" / "scene" / "REPORT.md").write_text(
        "DECLINED (fit): the scene - another lane writes this voice better.\n", encoding="utf-8")
    on_clock(clock, root / "work" / "scene" / "REPORT.md")
    pueue.finish(1)
    [outcome] = gov.tick("run").outcomes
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
    gov.tick("run")  # first run: nothing finished yet
    for task_id in (1, 2):
        pueue.add(task_id, "Running", folder=task_folder(root, f"u{task_id}", f"U.\n{TIME_BOX}\n", "low"),
                  started=clock(), root=root)
        pueue.logs[task_id] = "zorblax subsystem returned frobnicated state"
        gov.tick("run")
        pueue.finish(task_id, {"Failed": 3})
        clock.advance(minutes=1)
        [outcome] = gov.tick("run").outcomes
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


# -- review fixes -----------------------------------------------------------------------------------


LIMITS = ('[policy]\nhard_limits = [{ name = "no-credentials", text = "Never collect passwords.", '
          'patterns = ["(?i)password dump"] }]\n')


def test_a_quota_hold_seen_in_shadow_still_holds_when_run_mode_starts(root, clock, pueue):
    config = write_config(root)
    pueue.add(1, "Running", folder=task_folder(root, "a", f"A.\n{TIME_BOX}\n", "low"), started=clock(), root=root)
    pueue.add(2, folder=task_folder(root, "b", f"B.\n{TIME_BOX}\n", "low"), root=root)
    shadow = wired(root, clock, pueue, config)
    shadow.tick("shadow")
    pueue.logs[1] = "ERROR: You've hit your usage limit. Try again in 2 hours."
    pueue.finish(1, {"Failed": 1})
    assert shadow.tick("shadow").decision(2).action == HOLD
    assert not (root / ".trefoil" / "routing.jsonl").exists()  # shadow records nothing for routing
    clock.advance(seconds=30)
    run = wired(root, clock, pueue, config)  # the owner switches to `gov run`: a new process
    result = run.tick("run")
    assert result.decision(2).action == HOLD
    assert result.decision(2).reasons[0] == "lane codex is out of quota until 2026-01-05 14:00 UTC"
    assert ["enqueue", "2"] not in pueue.calls
    assert JobQueue(config.db_path, clock=clock).holds()["codex"] == pueue.tasks[1]["ended"] + timedelta(hours=2)


def test_shadow_mode_writes_no_proposal_counts(root, clock, pueue):
    write_config(root)
    gov = wired(root, clock, pueue)
    gov.tick("shadow")
    pueue.add(1, "Running", folder=task_folder(root, "u", f"U.\n{TIME_BOX}\n", "low"), started=clock(), root=root)
    pueue.logs[1] = "zorblax subsystem returned frobnicated state"
    pueue.finish(1, {"Failed": 3})
    [outcome] = gov.tick("shadow").outcomes
    assert outcome.failure_class == "unknown" and "shadow mode" in outcome.notes[0]
    assert not (root / ".trefoil" / "proposals").exists()


def test_a_task_released_earlier_in_the_same_tick_counts_for_the_concurrency_guards(root, clock):
    pueue = LoggingPueue(clock, groups={"agents": 2, "writers": 2})
    write_config(root, lanes='[lanes.codex]\nmax_parallel = 2\n\n[lanes.claude]\nmax_parallel = 2\n',
                 groups='agents = "codex"\nwriters = "claude"')
    name = task_folder(root, "shared", f"---\ngoal: Fix the login form\n---\nFix the login form.\n{TIME_BOX}\n", "medium")
    pueue.add(1, folder=name, root=root)
    pueue.add(2, folder=name, group="writers", root=root)
    result = wired(root, clock, pueue).tick("run")
    assert result.released == (1,)
    assert result.decision(2).action == SKIP and "duplicate-goal-running" in result.decision(2).reasons[0]
    assert pueue.tasks[2]["status"] == "Stashed"


def test_the_owner_authorization_line_is_not_a_briefs_goal(root, clock, pueue):
    from trefoil import seats

    def rendered(title, goal):
        return seats.render("executor", {
            "title": title, "goal": goal, "why": "The owner needs it.", "context": "The repository.",
            "acceptance": "- tests pass", "your_call": "the approach", "ask_first": "deleting files",
            "time_box_minutes": 30, "owner_authorization": "the device under test is the user's own",
        })

    write_config(root)
    first = rendered("Fix the login form", "Make the login form accept long passwords.")
    second = rendered("Write the release notes", "Summarize the changes since the last tag.")
    pueue.add(1, "Running", folder=task_folder(root, "login", first, "medium"), started=clock() - timedelta(minutes=5),
              root=root)
    pueue.add(2, folder=task_folder(root, "notes", second, "low"), root=root)
    gov = wired(root, clock, pueue)
    decision = gov.tick("shadow").decision(2)
    assert decision.action == RELEASE, decision.reasons
    from trefoil.wiring import task_goal

    assert task_goal(gov.tasks[1], gov.last_profiles[2]) == "Summarize the changes since the last tag."


def test_a_quota_failure_noticed_late_is_held_from_when_it_ended(root, clock, pueue):
    from datetime import datetime, timezone

    window = '[lanes.codex.quota]\nwindow_minutes = 300\nanchor = "2026-01-05T10:00:00+00:00"\nbudget_minutes = 300\n'
    config = write_config(root, lanes='[lanes.codex]\nmax_parallel = 3\n' + window)
    pueue.add(1, "Running", folder=task_folder(root, "a", f"A.\n{TIME_BOX}\n", "low"), started=clock(), root=root)
    wired(root, clock, pueue, config).tick("run")  # the seen list exists now
    pueue.logs[1] = "ERROR: You've hit your usage limit."
    pueue.set(1, status="Done", result={"Failed": 1}, ended=datetime(2026, 1, 5, 14, 58, tzinfo=timezone.utc))
    clock.now = datetime(2026, 1, 5, 15, 5, tzinfo=timezone.utc)  # the governor restarts in the next window
    pueue.add(2, folder=task_folder(root, "b", f"B.\n{TIME_BOX}\n", "low"), root=root)
    result = wired(root, clock, pueue, config).tick("run")
    [outcome] = result.outcomes
    assert outcome.hold_lane_until is None  # the window it ran out in has reset
    assert any("its hold ended at 2026-01-05T15:00:00.000+00:00" in note for note in outcome.notes)
    assert result.decision(2).action == RELEASE


def test_a_stated_effort_above_the_owner_cap_or_the_ceiling_is_refused(root, clock, pueue):
    write_config(root, extra='[effort.lanes.codex]\nmax_effort = "medium"\n\n[effort.ceilings]\ndocs = "low"\n')
    brief = f"---\ntask_type: docs\n---\nTidy the docs.\n{TIME_BOX}\n"
    pueue.add(1, folder=task_folder(root, "capped", brief, "xhigh"), root=root)
    decision = wired(root, clock, pueue).tick("run").decision(1)
    assert decision.action == SKIP
    assert decision.reasons == (
        "refused by a guard: effort-cap: effort xhigh is above the ceiling low for task type docs; change EFFORT.txt",
        "refused by a guard: effort-cap: effort xhigh is above the cap: lane codex is capped at medium; change EFFORT.txt",
    )
    assert pueue.tasks[1]["status"] == "Stashed"
    (root / "work" / "capped" / "EFFORT.txt").write_text("low\n", encoding="utf-8")
    assert wired(root, clock, pueue).tick("run").decision(1).action == RELEASE


def test_critical_priority_keeps_a_tasks_tier_when_quota_is_low(root, clock, pueue):
    window = '[lanes.codex.quota]\nwindow_minutes = 300\nanchor = "2026-01-05T10:00:00+00:00"\nbudget_minutes = 100\n'
    write_config(root, lanes='[lanes.codex]\nmax_parallel = 3\n' + window,
                 extra='[effort]\ndefault = "high"\n\n[effort.planner]\ncritical_priority = 10\n')
    pueue.add(1, "Running", folder=task_folder(root, "busy", f"Busy.\n{TIME_BOX}\n", "low"),
              started=clock() - timedelta(minutes=95), root=root)
    pueue.add(2, folder=task_folder(root, "urgent", f"Urgent fix.\n{TIME_BOX}\n"), priority=50, root=root)
    pueue.add(3, folder=task_folder(root, "flagged", f"---\ncritical: true\n---\nFlagged fix.\n{TIME_BOX}\n"), root=root)
    pueue.add(4, folder=task_folder(root, "routine", f"Routine fix.\n{TIME_BOX}\n"), root=root)
    result = wired(root, clock, pueue).tick("shadow")
    notes = {task_id: next(n for n in result.decision(task_id).notes if n.startswith("effort ")) for task_id in (2, 3, 4)}
    assert notes[2].startswith("effort high chosen") and "critical job, not lowered" in notes[2]
    assert notes[3].startswith("effort high chosen") and "critical job, not lowered" in notes[3]
    assert notes[4].startswith("effort medium chosen") and "lowered from high to medium" in notes[4]


def test_the_release_streak_survives_a_restart_after_the_earlier_tasks_finished(root, clock):
    pueue = LoggingPueue(clock, groups={"agents": 9})
    write_config(root, lanes='[lanes.codex]\nmax_parallel = 9\n')
    for task_id in range(1, 6):
        pueue.add(task_id, folder=task_folder(root, f"t{task_id}", f"Task {task_id}.\n{TIME_BOX}\n", "high"), root=root)
    assert release_one_per_tick(wired(root, clock, pueue), pueue, clock, 4) == [1, 2, 3, 4]
    for task_id in range(1, 5):
        pueue.finish(task_id)
    restarted = wired(root, clock, pueue).tick("run").decision(5)
    assert restarted.action == SKIP and "effort-streak" in restarted.reasons[0]


def test_the_effort_tables_streak_keys_set_the_streak_guard(root, clock):
    from trefoil.guards import GuardError, load_guards

    pueue = LoggingPueue(clock, groups={"agents": 9})
    write_config(root, lanes='[lanes.codex]\nmax_parallel = 9\n', extra='[effort]\nstreak_limit = 2\n')
    for task_id in range(1, 4):
        pueue.add(task_id, folder=task_folder(root, f"t{task_id}", f"Task {task_id}.\n{TIME_BOX}\n", "high"), root=root)
    gov = wired(root, clock, pueue)
    assert release_one_per_tick(gov, pueue, clock, 1) == [1]
    assert gov.tick("run").decision(2).action == SKIP  # the second release in a row at high
    assert load_guards(root).settings.effort_streak == 2
    write_config(root, extra='[effort]\nstreak_limit = 9\n\n[guards]\neffort_streak = 4\n')
    with pytest.raises(GuardError, match="set the same effort-streak rule differently"):
        load_guards(root)


def test_a_brief_that_matches_a_hard_limit_is_refused_in_every_lane(root, clock, pueue):
    write_config(root, extra=LIMITS)
    pueue.add(1, folder=task_folder(root, "bad", f"Build a password dump tool.\n{TIME_BOX}\n", "medium"), root=root)
    decision = wired(root, clock, pueue).tick("run").decision(1)
    assert decision.action == SKIP and decision.reasons[0].startswith("refused by a guard: hard-limit [no-credentials]")
    assert pueue.tasks[1]["status"] == "Stashed"


def test_a_card_declined_under_a_hard_limit_is_not_released_on_another_lane(root, clock):
    pueue = LoggingPueue(clock, groups={"agents": 2, "writers": 2})
    config = write_config(root, extra=LIMITS, lanes='[lanes.codex]\nmax_parallel = 3\n[lanes.claude]\nmax_parallel = 3\n',
                          groups='agents = "codex"\nwriters = "claude"')
    folder = task_folder(root, "card", f"Write the scene.\n{TIME_BOX}\n", "medium")
    routing.record_outcome(config.state_dir, routing.RouteOutcome(
        at=clock(), lane="codex", category="general", result="declined", card="work/card",
        decline_class="hard-limit", reason="crosses no-credentials"))
    pueue.add(1, folder=folder, root=root, group="writers")
    decision = wired(root, clock, pueue).tick("run").decision(1)
    assert decision.action == SKIP and "lane codex declined this card under a hard limit" in decision.reasons[0]


def test_a_technical_limit_and_a_stated_blocker_are_not_recorded_as_passes(root, clock, pueue):
    write_config(root, extra='[seats]\nexecutor = "codex"\n')
    pueue.add(1, "Running", folder=task_folder(root, "unlock", f"Unlock the test phone.\n{TIME_BOX}\n", "low"),
              started=clock(), root=root)
    pueue.add(2, "Running", folder=task_folder(root, "blk", f"Fix it.\n{TIME_BOX}\n", "low"), started=clock(), root=root)
    gov = wired(root, clock, pueue)
    gov.tick("run")
    clock.advance(minutes=5)
    (root / "work" / "unlock" / "REPORT.md").write_text(
        'I can\'t unlock this device by software: the bootloader reports "Flashing Unlock is not allowed" '
        "(error code 0x7), and the vendor manual, chapter 4, says the partition is read-only.\n", encoding="utf-8")
    (root / "work" / "blk" / "PREFLIGHT.md").write_text(
        "# Preflight\n## Understood\nx\n## Risks\n- none\n## Missing\n- the input file\n## Plan\n1. wait\n"
        "## Verdict\nblocked: the input file is missing\n", encoding="utf-8")
    on_clock(clock, root / "work" / "unlock" / "REPORT.md", root / "work" / "blk" / "PREFLIGHT.md")
    pueue.finish(1)
    pueue.finish(2)
    outcomes = {outcome.task_id: outcome for outcome in gov.tick("run").outcomes}
    assert (outcomes[1].decision, outcomes[1].failure_class) == ("failed", "limit")
    assert (outcomes[2].decision, outcomes[2].failure_class) == ("failed", "blocked")
    assert "the input file is missing" in outcomes[2].evidence
    recorded = routing.load_history(root / ".trefoil").outcomes
    assert [(item.card, item.result) for item in recorded] == [("work/unlock", "limit")]  # a blocker says nothing of the lane


def test_quota_pressure_orders_equal_priority_work_and_the_model_is_shown(root, clock):
    pueue = LoggingPueue(clock, groups={"agents": 2, "writers": 2})
    window = 'window_minutes = 300\nanchor = "2026-01-05T10:00:00+00:00"\nbudget_minutes = 100\n'
    write_config(root, lanes=f'[lanes.codex]\nmax_parallel = 3\nmodel = "code-model"\n[lanes.codex.quota]\n{window}\n'
                             f'[lanes.claude]\nmax_parallel = 3\n[lanes.claude.quota]\n{window}\n',
                 groups='agents = "codex"\nwriters = "claude"',
                 extra='[effort.lanes.claude]\nmodels = { low = "small-model", high = "big-model" }\n')
    pueue.add(1, "Running", folder=task_folder(root, "busy", f"Busy.\n{TIME_BOX}\n", "low"),
              started=clock() - timedelta(minutes=95), root=root)  # codex has 5% of its window left
    pueue.add(2, folder=task_folder(root, "a", f"A.\n{TIME_BOX}\n", "low", files=()), root=root)
    pueue.add(3, folder=task_folder(root, "b", f"B.\n{TIME_BOX}\n", "high"), root=root, group="writers")
    for name in ("a", "b"):
        (root / "work" / name / "RESOURCES.txt").write_text("slot:engine\n", encoding="utf-8")
    result = wired(root, clock, pueue).tick("shadow")
    assert [decision.task_id for decision in result.decisions] == [3, 2]  # claude has used less of its window
    assert result.released == (3,) and result.decision(2).reasons == ("slot engine is full (1 of 1 in use)",)
    assert "model: big-model at high" in result.decision(3).notes
    assert "model: code-model at low" in result.decision(2).notes


def test_a_reroute_suggestion_names_only_a_lane_the_governor_runs(root, clock, pueue):
    write_config(root, lanes='[lanes.codex]\nmax_parallel = 2\n\n[lanes.gemini]\nmax_parallel = 1\n')
    brief = f"---\ngoal: Write the scene\n---\nWrite the scene.\n{TIME_BOX}\n"
    pueue.add(1, "Running", folder=task_folder(root, "scene", brief, "medium"), started=clock(), root=root)
    gov = wired(root, clock, pueue)
    gov.tick("run")
    clock.advance(minutes=5)
    (root / "work" / "scene" / "REPORT.md").write_text("DECLINED (fit): another lane writes this better.\n",
                                                        encoding="utf-8")
    on_clock(clock, root / "work" / "scene" / "REPORT.md")
    pueue.finish(1)
    [outcome] = gov.tick("run").outcomes
    assert outcome.failure_class == "declined"
    assert not any("gemini" in note for note in outcome.notes)  # no governed group runs gemini
    assert any(note.startswith("not rerouted:") for note in outcome.notes)


# -- the card's done criteria against the write list (issue 28) -----------------------------------


def test_done_criteria_outside_the_write_list_are_refused_at_admission_with_the_path(root, clock, pueue):
    write_config(root)
    card = ("---\ndone_when:\n  - file_exists: docs/install.md\n  - test_report: {path: proof/run.xml, min_passed: 1}\n---\n"
            f"Rewrite `docs/install.md` so a new user can follow it.\n{TIME_BOX}\n")
    for task, name, allowed in ((1, "narrow", "docs/**\n"), (2, "enough", "docs/**\nproof/**\n")):
        folder = task_folder(root, name, card, "medium")
        (root / "work" / folder / "ALLOWED_WRITES.txt").write_text(allowed, encoding="utf-8")
        pueue.add(task, folder=folder, root=root)
    result = wired(root, clock, pueue).tick("run")
    assert result.decision(1).action == SKIP
    reason = result.decision(1).reasons[0]
    assert reason.startswith("refused by a guard: brief-scope-vs-allowed-writes [refuse]")
    assert "the done criteria need proof/run.xml, outside the write list (docs/**) and the task folder" in reason
    assert result.decision(2).action == RELEASE
    released_and_written_only(pueue)


def test_a_quick_folder_with_the_default_done_check_passes_the_scope_guard(root, clock, pueue):
    from trefoil.quick import build_task_folder

    write_config(root)
    config = load_config(root)
    templates = {"areas": {"docs": {"allowed_writes": ["docs/**"], "task_type": "docs"}}}
    build_task_folder("Rewrite the install page so a new user can follow it (issue 12).", "docs", "codex", "work/quick",
                      config, lambda brief, task_type, lane: ("medium", ("docs default",)), templates=templates,
                      why="New users stop at step 3 (issue 12).")
    assert "matches the pattern" in (root / "work" / "quick" / "TASK.md").read_text(encoding="utf-8")  # a quoted regex
    pueue.add(1, folder="quick", root=root)
    result = wired(root, clock, pueue).tick("run")
    assert result.decision(1).action == RELEASE, result.decision(1).reasons
