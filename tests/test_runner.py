"""The worker end to end, with fake agents and a fake hardware backend."""

import threading
import time
from datetime import datetime, timedelta, timezone

from trefoil import outcomes
from trefoil.adapters import FakeAdapter, RunResult
from trefoil.hardware import FakeBackend, GpuReading, HardwareReading
from trefoil.hardware.fake import IDLE
from trefoil.jobqueue import DONE, FAILED, NEEDS_WORK, QUEUED, RUNNING, JobQueue
from trefoil.runner import RELEASED, Worker

from conftest import ManualClock, make_card, make_config


class Tracker:
    """A fake agent body that records how many runs overlap, per resource class."""

    def __init__(self, hold_s=0.15):
        self.hold_s = hold_s
        self.lock = threading.Lock()
        self.active: dict[str, int] = {}
        self.peak: dict[str, int] = {}
        self.order: list[str] = []

    def behavior(self, resource_class):
        def run(request):
            with self.lock:
                self.active[resource_class] = self.active.get(resource_class, 0) + 1
                self.peak[resource_class] = max(self.peak.get(resource_class, 0), self.active[resource_class])
                self.order.append(resource_class)
            time.sleep(self.hold_s)
            with self.lock:
                # one writer at a time, so no other job's gate ever sees a half-written file
                evidence = request.cwd / "out.txt"
                if not evidence.exists():
                    evidence.write_text("evidence", encoding="utf-8")
                self.active[resource_class] -= 1
            return "finished"

        return run


def worker_for(config, adapters, backend=None, clock=None, log=None):
    queue = JobQueue(config.db_path, clock=clock) if clock else JobQueue(config.db_path)
    lines = []
    kwargs = {"clock": clock} if clock else {}
    worker = Worker(config, queue, backend or FakeBackend(IDLE), adapters, log=log or lines.append, **kwargs)
    return worker, queue, lines


_EVIDENCE_LOCK = threading.Lock()


def write_evidence(request):
    with _EVIDENCE_LOCK:  # jobs share the project folder; never let a gate see a half-written file
        evidence = request.cwd / "out.txt"
        if not evidence.exists():
            evidence.write_text("evidence", encoding="utf-8")
    return "wrote out.txt"


# -- the definition-of-done behaviors ---------------------------------------------


def test_two_gpu_heavy_tasks_run_one_after_the_other_never_together(config):
    tracker = Tracker()
    worker, queue, _ = worker_for(config, {"claude": FakeAdapter("claude", tracker.behavior("gpu-heavy"))})
    first = queue.submit(make_card(goal="render A", resource_class="gpu-heavy"), role="r")
    second = queue.submit(make_card(goal="render B", resource_class="gpu-heavy"), role="r")
    summary = worker.run()
    assert summary.finished == {first.id: DONE, second.id: DONE}
    assert tracker.peak["gpu-heavy"] == 1
    a, b = queue.get(first.id), queue.get(second.id)
    assert a.finished_at <= b.started_at  # strictly one after the other, in submit order


def test_light_jobs_overlap_while_a_gpu_heavy_job_runs_alone(config):
    tracker = Tracker(hold_s=0.3)
    adapters = {
        "claude": FakeAdapter("claude", tracker.behavior("gpu-heavy")),
        "codex": FakeAdapter("codex", tracker.behavior("light")),
    }
    worker, queue, _ = worker_for(config, adapters)
    for _ in range(2):
        queue.submit(make_card(lane="claude", resource_class="gpu-heavy"), role="r")
    for _ in range(3):
        queue.submit(make_card(lane="codex", resource_class="light"), role="r")
    summary = worker.run()
    assert set(summary.finished.values()) == {DONE} and summary.started == 5
    assert tracker.peak["gpu-heavy"] == 1
    assert tracker.peak["light"] >= 2


def test_task_with_missing_evidence_is_refused(config):
    worker, queue, _ = worker_for(config, {"claude": FakeAdapter("claude", lambda request: "All done, tests pass!")})
    job = queue.submit(make_card(done_when="- file_exists: out.txt"), role="r")
    summary = worker.run()
    assert summary.finished == {job.id: NEEDS_WORK}
    refused = queue.get(job.id)
    assert refused.state == NEEDS_WORK
    assert refused.evidence == [
        {"kind": "file_exists", "description": "file exists and is not empty: out.txt", "passed": False, "detail": "missing: out.txt"}
    ]
    assert (config.job_dir(job.id) / "evidence.json").is_file()


def test_task_is_done_only_when_every_check_passes(config, root):
    worker, queue, _ = worker_for(config, {"claude": FakeAdapter("claude", write_evidence)})
    done = queue.submit(make_card(done_when="- file_exists: out.txt"), role="r")
    partial = queue.submit(make_card(done_when="- file_exists: out.txt\n- file_exists: never.txt"), role="r")
    worker.run()
    assert queue.get(done.id).state == DONE
    assert queue.get(partial.id).state == NEEDS_WORK
    assert [item["passed"] for item in queue.get(partial.id).evidence] == [True, False]


# -- failures ----------------------------------------------------------------------


def test_a_failed_agent_run_is_failed_and_the_gate_does_not_run(config):
    crash = FakeAdapter("claude", lambda request: RunResult(exit_code=2, error="claude CLI exited with code 2: boom"))
    worker, queue, _ = worker_for(config, {"claude": crash})
    job = queue.submit(make_card(), role="r")
    worker.run()
    failed = queue.get(job.id)
    assert failed.state == FAILED and failed.evidence is None
    assert failed.result["error"] == "claude CLI exited with code 2: boom"


def test_a_missing_cli_fails_the_job_with_a_clear_reason(config):
    worker, queue, _ = worker_for(config, {"claude": FakeAdapter("claude", installed=False)})
    job = queue.submit(make_card(), role="r")
    worker.run()
    assert queue.get(job.id).result["error"] == "claude CLI not found on PATH"


def test_an_exception_inside_a_job_does_not_stop_the_worker(config):
    def explode(request):
        raise RuntimeError("adapter bug")

    adapters = {"claude": FakeAdapter("claude", explode), "codex": FakeAdapter("codex", write_evidence)}
    worker, queue, _ = worker_for(config, adapters)
    broken = queue.submit(make_card(lane="claude"), role="r")
    fine = queue.submit(make_card(lane="codex"), role="r")
    summary = worker.run()
    assert summary.finished == {broken.id: FAILED, fine.id: DONE}
    assert "internal error: RuntimeError: adapter bug" in queue.get(broken.id).result["error"]


def test_a_job_on_an_unconfigured_lane_fails(config):
    worker, queue, _ = worker_for(config, {})
    job = queue.submit(make_card(lane="mystery"), role="r")
    worker.run()
    assert queue.get(job.id).result["error"] == "lane 'mystery' is not configured"


# -- what the agent is given ---------------------------------------------------------


def test_the_agent_gets_the_goal_checks_and_limits_and_the_lane_settings(root):
    config = make_config(root, lanes={"claude": {"model": "model-x", "role": "implementer"}})
    fake = FakeAdapter("claude", write_evidence)
    worker, queue, _ = worker_for(config, {"claude": fake})
    card = make_card(goal="Write the report", extra="quota: {max_minutes: 2, max_turns: 9}", body="Use plain words.")
    job = queue.submit(card, role="implementer")
    worker.run()
    request = fake.requests[0]
    assert request.cwd == root and request.timeout_s == 120.0 and request.max_turns == 9 and request.model == "model-x"
    assert "# Task: Write the report" in request.prompt
    assert "role `implementer`" in request.prompt
    assert "Use plain words." in request.prompt
    assert "- file exists and is not empty: out.txt" in request.prompt
    assert "Wall-clock limit: 2 minutes" in request.prompt and "Turn limit: 9" in request.prompt
    assert (config.job_dir(job.id) / "prompt.md").read_text(encoding="utf-8") == request.prompt


# -- outcomes ------------------------------------------------------------------------


def test_outcomes_are_recorded_per_lane_role_and_task_type(root):
    config = make_config(root, lanes={"claude": {"model": "model-x"}})
    adapters = {"claude": FakeAdapter("claude", write_evidence), "codex": FakeAdapter("codex", lambda request: "nothing")}
    worker, queue, _ = worker_for(config, adapters)
    queue.submit(make_card(lane="claude", extra="task_type: docs"), role="writer")
    queue.submit(make_card(lane="codex", extra="task_type: bugfix", done_when="- file_exists: never.txt"), role="implementer")
    worker.run()
    recorded = {(o.lane, o.role, o.task_type, o.model, o.state, o.passed) for o in outcomes.list_outcomes(config.db_path)}
    assert recorded == {
        ("claude", "writer", "docs", "model-x", DONE, True),
        ("codex", "implementer", "bugfix", "", NEEDS_WORK, False),
    }
    assert all(o.duration_s >= 0 and o.attempt == 1 for o in outcomes.list_outcomes(config.db_path))


# -- admission through the worker --------------------------------------------------------


def test_hot_gpu_holds_the_queue_and_says_why(config):
    hot = HardwareReading(5.0, 4000.0, 32000.0, gpus=(GpuReading(0, "GPU", 1000.0, 24000.0, temperature_c=95.0),))
    fake = FakeAdapter("claude", write_evidence)
    worker, queue, _ = worker_for(config, {"claude": fake}, backend=FakeBackend(hot))
    job = queue.submit(make_card(resource_class="gpu-heavy"), role="r")
    summary = worker.run()
    assert summary.started == 0 and fake.requests == []
    assert summary.held == [(job.id, "GPU 0 at 95 C is over the 85 C threshold; not admitting new jobs")]
    assert queue.get(job.id).state == QUEUED


def test_admission_resumes_when_the_machine_cools_down(config):
    hot = HardwareReading(5.0, 4000.0, 32000.0, gpus=(GpuReading(0, "GPU", 1000.0, 24000.0, temperature_c=95.0),))
    worker, queue, _ = worker_for(config, {"claude": FakeAdapter("claude", write_evidence)}, backend=FakeBackend([hot, hot, IDLE]))
    job = queue.submit(make_card(resource_class="gpu-heavy"), role="r")
    summary = worker.run(watch=True, max_jobs=1)
    assert summary.finished == {job.id: DONE}


def quota_config(root, budget=30):
    return make_config(
        root,
        lanes={"claude": {"quota": {
            "window_minutes": 300, "anchor": "2026-01-05T00:00:00+00:00", "budget_minutes": budget,
            "default_job_minutes": 10, "backfill_minutes": 30,
        }}},
    )


def test_quota_window_holds_a_job_that_would_run_past_the_budget(root):
    config = quota_config(root, budget=30)
    clock = ManualClock(datetime(2026, 1, 5, 1, 0, tzinfo=timezone.utc))

    def slow_agent(request):
        clock.advance(minutes=25)  # the run "takes" 25 minutes of the window
        return write_evidence(request)

    worker, queue, _ = worker_for(config, {"claude": FakeAdapter("claude", slow_agent)}, clock=clock)
    # gpu-heavy so the two run one at a time and the second is judged after the first finished
    first = queue.submit(make_card(resource_class="gpu-heavy"), role="r")
    second = queue.submit(make_card(resource_class="gpu-heavy"), role="r")
    summary = worker.run()
    assert summary.finished == {first.id: DONE}
    assert len(summary.held) == 1 and summary.held[0][0] == second.id
    assert "needs about 10 min but lane claude has 5 of 30 min left" in summary.held[0][1]
    # after the window resets, the held job is admitted
    clock.advance(hours=5)
    assert worker.run().finished == {second.id: DONE}


def test_backfill_job_fills_leftover_quota_before_the_reset(root):
    config = quota_config(root, budget=60)
    clock = ManualClock(datetime(2026, 1, 5, 1, 0, tzinfo=timezone.utc))
    worker, queue, _ = worker_for(config, {"claude": FakeAdapter("claude", write_evidence)}, clock=clock)
    hygiene = queue.submit(make_card(goal="hygiene", extra="quota: {window_policy: backfill, max_minutes: 10}"), role="r")
    early = worker.run()
    assert early.started == 0 and "waits for the last 30 min" in early.held[0][1]
    clock.advance(hours=3, minutes=45)  # 15 minutes before the reset at 05:00
    assert worker.run().finished == {hygiene.id: DONE}


def test_vendor_usage_overrides_the_local_count_when_an_adapter_can_read_it(root):
    config = quota_config(root, budget=100)
    clock = ManualClock(datetime(2026, 1, 5, 1, 0, tzinfo=timezone.utc))
    fake = FakeAdapter("claude", write_evidence, usage=0.95)  # the CLI says 95% of the window is used
    worker, queue, _ = worker_for(config, {"claude": fake}, clock=clock)
    job = queue.submit(make_card(), role="r")
    summary = worker.run()
    assert summary.started == 0
    assert "has 5 of 100 min left" in summary.held[0][1] and summary.held[0][0] == job.id


# -- restart and stop ----------------------------------------------------------------------


def test_a_new_worker_picks_up_the_queue_left_by_an_earlier_one(config):
    first_worker, queue, _ = worker_for(config, {"claude": FakeAdapter("claude", write_evidence)})
    a = queue.submit(make_card(goal="a"), role="r")
    b = queue.submit(make_card(goal="b"), role="r")
    assert first_worker.run(max_jobs=1).finished == {a.id: DONE}
    second_worker, queue_again, _ = worker_for(config, {"claude": FakeAdapter("claude", write_evidence)})
    assert queue_again.get(b.id).state == QUEUED
    assert second_worker.run().finished == {b.id: DONE}


def test_jobs_abandoned_by_a_dead_worker_are_requeued_and_run(config):
    from trefoil.jobqueue import Verdict
    from trefoil.procs import ProcessIdentity

    worker, queue, lines = worker_for(config, {"claude": FakeAdapter("claude", write_evidence)})
    job = queue.submit(make_card(), role="r")
    queue.claim_next(lambda job, facts: Verdict(True), ProcessIdentity(pid=999_991, started=1.0))  # a worker that died
    assert queue.get(job.id).state == RUNNING
    summary = worker.run()
    assert summary.finished == {job.id: DONE}
    assert queue.get(job.id).attempts == 2
    assert any("requeued" in line for line in lines)


def test_a_cancelled_run_goes_back_to_the_queue(config):
    cancelled = FakeAdapter("claude", lambda request: RunResult(exit_code=None, cancelled=True, error="cancelled"))
    worker, queue, _ = worker_for(config, {"claude": cancelled})
    job = queue.submit(make_card(), role="r")
    summary = worker.run(max_jobs=1)
    assert summary.finished == {job.id: RELEASED}
    released = queue.get(job.id)
    assert released.state == QUEUED and "interrupted" in released.hold_reason
    assert outcomes.list_outcomes(config.db_path) == []


def test_the_worker_logs_starts_and_results(config):
    worker, queue, lines = worker_for(config, {"claude": FakeAdapter("claude", write_evidence)})
    job = queue.submit(make_card(goal="Log me"), role="r")
    worker.run()
    assert lines == [f"started {job.id} (light, claude): Log me", f"{job.id} done"]


def test_finish_and_usage_rollback_together(config, monkeypatch):
    import pytest
    worker, queue, _ = worker_for(config, {})
    job = queue.submit(make_card(), role="r")
    running = worker.claim()
    original = outcomes.insert

    def interrupt(conn, record):
        original(conn, record)
        raise RuntimeError("simulated interruption")

    monkeypatch.setattr(outcomes, "insert", interrupt)
    with pytest.raises(RuntimeError):
        worker._finish(running, DONE, {}, [])
    assert queue.get(job.id).state == RUNNING
    assert not outcomes.list_outcomes(config.db_path)
    monkeypatch.setattr(outcomes, "insert", original)
    finished = worker._finish(running, DONE, {}, [])
    assert outcomes.list_outcomes(config.db_path)[0].finished_at == finished.finished_at


def test_b2_noignore(root, config):
    from conftest import init_git
    import shutil
    if not shutil.which("git"):
        import pytest
        pytest.skip("needs git")
    init_git(root)

    def write(request):
        (root / "src").mkdir()
        (root / "src/a.txt").write_text("ok")
        return "done"

    worker, queue, _ = worker_for(config, {"claude": FakeAdapter("claude", write)})
    job = queue.submit(make_card(done_when="- file_exists: src/a.txt\n- diff_paths: ['src/**']"), role="r")
    assert worker.run().finished == {job.id: DONE}
    ignore = config.state_dir / ".gitignore"
    assert ignore.read_text().strip() == "*"
    ignore.write_text("# custom")
    from trefoil.gitutil import changed_paths, head_commit
    assert changed_paths(root, head_commit(root)) == (["src/a.txt"], "")
    assert queue.get(job.id).state == DONE and ignore.read_text() == "# custom"


def test_worker_uses_vendor_reset_before_cooldown(root, clock):
    cfg = make_config(root, lanes={"agy": {"adapter": "gemini", "cooldown_minutes": 5}})
    stop = RunResult(exit_code=1, error="RESOURCE_EXHAUSTED. Resets in 4h2m47s")
    worker, queue, _ = worker_for(cfg, {"agy": FakeAdapter("agy", lambda req: stop)}, clock=clock)
    queue.submit(make_card(lane="agy"), role="r")
    assert worker.run().started == 1
    assert queue.holds()["agy"] == clock() + timedelta(hours=4, minutes=2, seconds=47)


def test_exhaustion_replay_survives_restart(root, clock):
    cfg = make_config(root, limits={"light": 1}, lanes={"agy": {"adapter": "gemini", "cooldown_minutes": 5}})
    ran = []

    def vendor(req):
        ran.append(req)
        if len(ran) > 2 and len(ran) <= 3:
            return RunResult(exit_code=1, error="RESOURCE_EXHAUSTED")
        return write_evidence(req)

    adapters = {"agy": FakeAdapter("agy", vendor)}
    worker, queue, _ = worker_for(cfg, adapters, clock=clock)
    for i in range(13):
        queue.submit(make_card(lane="agy", goal=str(i) + " bulk"), role="r")
    first = worker.run()
    assert len(first.finished) == 2 and len(first.held) == 11
    assert all("lane agy out until 12:05" in reason for _, reason in first.held)
    assert all(j.attempts == 0 for j in queue.list([QUEUED]))
    other, _, _ = worker_for(cfg, adapters, clock=clock)
    assert other.run().started == 0 and len(ran) == 3
    clock.advance(minutes=5)
    assert other.run().started == 11 and len(queue.list([DONE])) == 13
    assert len(outcomes.list_outcomes(cfg.db_path)) == 13


def test_e3b_deputy_peak(root):
    tracker = Tracker(0.4)
    cfg = make_config(root, limits={"light": 13}, lanes={"deputy": {"adapter": "claude", "max_parallel": 3}})
    worker, queue, _ = worker_for(cfg, {"deputy": FakeAdapter("deputy", tracker.behavior("all"))})
    for i in range(6):
        queue.submit(make_card(lane="deputy", resource_class="light" if i != 2 else "browser"), role="r")
    assert worker.run().started == 6
    assert tracker.peak["all"] == 3


def test_e5_pool_weighted_reservations_across_workers_and_finished_usage(root, clock):
    cfg = make_config(root, accounts={"shared": {"budget_minutes": 60, "max_parallel": 3}},
                      lanes={"a": {"adapter": "fake", "account": "shared", "cost_weight": 2},
                             "b": {"adapter": "fake", "account": "shared"}})
    one, queue, _ = worker_for(cfg, {}, clock=clock)
    two, _, _ = worker_for(cfg, {}, clock=clock)
    for lane in ("a", "b", "b", "a", "b", "a"):
        queue.submit(make_card(lane=lane, extra="quota: {max_minutes: 20, window_policy: ignore}"), role="r")
    a, b = one.claim(), two.claim()
    assert (a.lane, b.lane) == ("a", "b") and not one.claim()
    clock.advance(minutes=20)
    one._finish(a, DONE, {}, [])
    two._finish(b, DONE, {}, [])
    assert not two.claim()
    assert "0 weighted min left" in queue.list([QUEUED])[0].hold_reason
    clock.advance(minutes=300)
    assert one.claim()


def test_account_parallel_limit_across_lanes(root):
    cfg = make_config(root, accounts={"shared": {"max_parallel": 1}},
                      lanes={name: {"account": "shared"} for name in ("codex", "claude")})
    worker, queue, _ = worker_for(cfg, {})
    for name in ("codex", "claude"):
        queue.submit(make_card(lane=name), role="r")
    assert worker.claim() and not worker.claim()


def test_running_cancel_is_seen_only_by_the_owning_worker(config):
    def running(req):
        queue.cancel(job.id)
        assert req.cancel.is_set()
        return RunResult(exit_code=None, cancelled=True)
    worker, queue, _ = worker_for(config, {"claude": FakeAdapter("claude", running)})
    job = queue.submit(make_card(), role="r")
    assert worker.run().finished == {job.id: "cancelled"}


# -- review fix: declared slots and locks, authorization and hard limits in the built-in worker --------


def test_declared_engine_slots_serialise_jobs_and_the_prompt_carries_authorization_and_limits(root):
    (root / "trefoil.toml").write_text(
        '[policy]\nhard_limits = [{ name = "no-credentials", text = "Never collect passwords." }]\n', encoding="utf-8")
    config = make_config(root, limits={"light": 4})
    tracker = Tracker(hold_s=0.2)
    prompts = []
    base = tracker.behavior("light")

    def behave(request):
        prompts.append(request.prompt)
        return base(request)

    extra = "resources: [slot:engine, lock:engine]\nowner_authorization: the device is the user's own"
    worker, queue, _ = worker_for(config, {"claude": FakeAdapter("claude", behave)})
    queue.submit(make_card(goal="open engine A", extra=extra), role="r")
    queue.submit(make_card(goal="open engine B", extra=extra), role="r")
    queue.submit(make_card(goal="write the notes"), role="r")
    summary = worker.run()
    assert len(summary.finished) == 3
    assert tracker.peak["light"] == 2  # the engine jobs never overlap; the notes job runs beside one of them
    engine_prompts = [prompt for prompt in prompts if "open engine" in prompt]
    assert all(prompt.startswith("Owner authorization: the device is the user's own\n") for prompt in engine_prompts)
    assert all("## Hard limits" in prompt and "- Never collect passwords." in prompt for prompt in prompts)
