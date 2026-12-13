"""The worker behind ``trefoil run``: claim admissible jobs, run the agent, run the gate, record."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import timedelta

from trefoil import outcomes
from trefoil.adapters.base import AgentAdapter, RunRequest, RunResult
from trefoil.config import Config
from trefoil.gate import GateContext, GateResult, evaluate
from trefoil.gitutil import head_commit
from trefoil.hardware.base import HardwareBackend, HardwareReading
from trefoil.jobqueue import DONE, FAILED, NEEDS_WORK, QUEUED, Job, JobQueue, QueueFacts, Verdict
from trefoil.procs import ProcessIdentity, is_alive
from trefoil.prompts import build_prompt
from trefoil.quota import QuotaState, estimate_minutes, overlap_minutes, window_bounds
from trefoil.scheduler import JobView, Snapshot, decide
from trefoil.timeutil import Clock, utcnow

RELEASED = "released"
WARMUP = timedelta(seconds=60)  # how long a started job's load is assumed to be still invisible
_FINAL_TEXT_LIMIT = 20_000


@dataclass
class RunSummary:
    started: int = 0
    finished: dict[str, str] = field(default_factory=dict)  # job id -> final state (or "released")
    held: list[tuple[str, str]] = field(default_factory=list)  # (job id, reason) still queued at exit
    interrupted: bool = False

    @property
    def all_done(self) -> bool:
        return all(state == DONE for state in self.finished.values())


class Worker:
    def __init__(
        self,
        config: Config,
        queue: JobQueue,
        backend: HardwareBackend,
        adapters: Mapping[str, AgentAdapter],
        clock: Clock = utcnow,
        sleep: Callable[[float], None] = time.sleep,
        log: Callable[[str], None] = print,
    ):
        self.config = config
        self.queue = queue
        self.backend = backend
        self.adapters = adapters
        self._clock = clock
        self._sleep = sleep
        self._log = log
        self._identity = ProcessIdentity.current()

    # -- the loop ----------------------------------------------------------

    def run(self, watch: bool = False, max_jobs: int | None = None) -> RunSummary:
        """Drain the queue. Without ``watch`` the worker exits once nothing is running
        and nothing more can be admitted; held jobs stay queued and are reported."""
        summary = RunSummary()
        cancel = threading.Event()
        active: dict[Future[str], Job] = {}
        poll = self.config.poll_seconds
        pool = ThreadPoolExecutor(max_workers=max(1, sum(self.config.limits.values())), thread_name_prefix="trefoil-job")
        try:
            while True:
                self._recover()
                while max_jobs is None or summary.started < max_jobs:
                    job = self.claim()
                    if job is None:
                        break
                    summary.started += 1
                    self._log(f"started {job.id} ({job.resource_class}, {job.lane}): {job.card.goal}")
                    active[pool.submit(self._execute_safely, job, cancel)] = job
                if not active:
                    if not watch or (max_jobs is not None and summary.started >= max_jobs):
                        break
                    self._sleep(poll)
                    continue
                finished, _ = wait(active, timeout=poll, return_when=FIRST_COMPLETED)
                for future in finished:
                    job = active.pop(future)
                    summary.finished[job.id] = future.result()
                self.queue.heartbeat([job.id for job in active.values()])
        except KeyboardInterrupt:
            summary.interrupted = True
            cancel.set()
            self._log("stopping: asking running agents started by this worker to stop")
            for future, job in active.items():
                summary.finished[job.id] = future.result()
        finally:
            cancel.set()
            pool.shutdown(wait=True)
        summary.held = [(job.id, job.hold_reason) for job in self.queue.list([QUEUED])]
        return summary

    def claim(self) -> Job | None:
        """One admission pass: start the first queued job the scheduler admits."""
        reading = self.backend.read()
        usage = self._vendor_usage()
        cache: dict[str, object] = {}

        def verdict(job: Job, facts: QueueFacts) -> Verdict:
            if "snapshot" not in cache:
                cache["snapshot"] = self._snapshot(facts, reading, usage)
            admission = decide(self._view(job), cache["snapshot"], self.config)  # type: ignore[arg-type]
            return Verdict(admission.admit, admission.summary)

        return self.queue.claim_next(verdict, self._identity)

    def _recover(self) -> None:
        for note in self.queue.recover(is_alive, self.config.max_attempts):
            self._log(f"{note.job_id} {note.action}: {note.detail}")

    # -- scheduling inputs -------------------------------------------------

    def _view(self, job: Job) -> JobView:
        return JobView(
            id=job.id,
            lane=job.lane,
            resource_class=job.resource_class,
            window_policy=job.card.quota.window_policy,
            estimate_minutes=estimate_minutes(job.card.quota, self.config.lane(job.lane)),
        )

    def _vendor_usage(self) -> dict[str, float]:
        usage: dict[str, float] = {}
        for name, lane in self.config.lanes.items():
            adapter = self.adapters.get(name)
            if lane.quota is None or adapter is None:
                continue
            try:
                fraction = adapter.read_usage()
            except Exception:
                fraction = None
            if fraction is not None:
                usage[name] = min(1.0, max(0.0, float(fraction)))
        return usage

    def _snapshot(self, facts: QueueFacts, reading: HardwareReading, usage: Mapping[str, float]) -> Snapshot:
        now = self._clock()
        states: dict[str, QuotaState] = {}
        for name, lane in self.config.lanes.items():
            if lane.quota is None:
                continue
            start, end = window_bounds(lane.quota, now)
            running_left = 0.0
            running_total = 0.0
            for job in facts.running:
                if job.lane != name or job.started_at is None or job.card.quota.window_policy == "ignore":
                    continue
                estimate = estimate_minutes(job.card.quota, lane)
                elapsed = overlap_minutes(job.started_at, now, start, end)
                running_total += max(elapsed, estimate)
                running_left += max(0.0, estimate - elapsed)
            if name in usage:
                used = usage[name] * lane.quota.budget_minutes + running_left
                source = "cli"
            else:
                finished = sum(
                    overlap_minutes(begin, finish, start, end) for begin, finish in facts.finished_runs(name, start)
                )
                used = finished + running_total
                source = "trefoil"
            states[name] = QuotaState(
                lane=name,
                window_start=start,
                window_end=end,
                budget_minutes=lane.quota.budget_minutes,
                used_minutes=used,
                backfill_minutes=lane.quota.backfill_minutes,
                source=source,
            )

        normal_waiting: dict[str, bool] = {}
        for job in facts.queued:
            if job.card.quota.window_policy != "normal":
                continue
            state = states.get(job.lane)
            fits = state is None or estimate_minutes(job.card.quota, self.config.lane(job.lane)) <= state.remaining_minutes
            normal_waiting[job.lane] = normal_waiting.get(job.lane, False) or fits

        warming: dict[str, int] = {}
        for job in facts.running:
            if job.started_at is not None and now - job.started_at < WARMUP:
                warming[job.resource_class] = warming.get(job.resource_class, 0) + 1

        return Snapshot(
            now=now,
            running=facts.running_counts(),
            hardware=reading,
            quota=states,
            normal_waiting=normal_waiting,
            warming=warming,
        )

    # -- running one job -----------------------------------------------------

    def _execute_safely(self, job: Job, cancel: threading.Event) -> str:
        try:
            state = self._execute(job, cancel)
        except Exception as exc:  # a broken job must not take the worker down
            state = FAILED
            self._finish(job, FAILED, {"error": f"internal error: {type(exc).__name__}: {exc}"}, None)
        self._log(f"{job.id} {state}")
        return state

    def _execute(self, job: Job, cancel: threading.Event) -> str:
        root = self.config.root
        job_dir = self.config.job_dir(job.id)
        job_dir.mkdir(parents=True, exist_ok=True)
        lane = self.config.lane(job.lane)
        adapter = self.adapters.get(job.lane)
        if lane is None or adapter is None:
            self._finish(job, FAILED, {"error": f"lane {job.lane!r} is not configured"}, None)
            return FAILED

        prompt = build_prompt(job.card, job.role, self.extra_prompt_sections(job))
        (job_dir / "prompt.md").write_text(prompt, encoding="utf-8")
        start_commit = head_commit(root)
        self.queue.set_start_commit(job.id, start_commit)

        request = RunRequest(
            prompt=prompt,
            cwd=root,
            job_dir=job_dir,
            timeout_s=job.card.quota.max_minutes * 60.0 if job.card.quota.max_minutes is not None else None,
            max_turns=job.card.quota.max_turns,
            model=lane.model,
            cancel=cancel,
        )
        result = adapter.run(request, on_spawn=lambda pid: self._note_child(job.id, pid))
        if result.cancelled:
            self.queue.release(job.id, "interrupted: the worker was stopped; it will run again")
            return RELEASED

        result_doc = {
            "exit_code": result.exit_code,
            "timed_out": result.timed_out,
            "duration_s": round(result.duration_s, 3),
            "error": result.error,
            "final_text": result.final_text[-_FINAL_TEXT_LIMIT:],
        }
        if not result.ok:
            if not result_doc["error"]:
                result_doc["error"] = f"agent run failed with exit code {result.exit_code}"
            self._finish(job, FAILED, result_doc, None)
            return FAILED

        gate = evaluate(job.card.done_when, GateContext(root=root, start_commit=start_commit))
        (job_dir / "evidence.json").write_text(json.dumps(gate.to_list(), indent=2), encoding="utf-8")
        state = DONE if gate.passed else NEEDS_WORK
        finished = self._finish(job, state, result_doc, gate.to_list())
        self.after_job(finished, result, gate)
        return state

    def _finish(self, job: Job, state: str, result: dict, evidence: list | None) -> Job:
        finished = self.queue.finish(job.id, state, result, evidence)
        lane = self.config.lane(job.lane)
        outcomes.record(
            self.config.db_path,
            outcomes.Outcome(
                job_id=job.id,
                attempt=job.attempts,
                lane=job.lane,
                role=job.role,
                task_type=job.task_type,
                model=lane.model if lane else "",
                state=state,
                passed=state == DONE,
                started_at=job.started_at or finished.finished_at or self._clock(),
                finished_at=finished.finished_at or self._clock(),
            ),
        )
        return finished

    def _note_child(self, job_id: str, pid: int) -> None:
        identity = ProcessIdentity.of(pid)
        if identity is not None:
            self.queue.set_child(job_id, identity)

    # -- extension points for handoffs (filled in by later milestones) -------

    def extra_prompt_sections(self, job: Job) -> tuple[tuple[str, str], ...]:
        return ()

    def after_job(self, job: Job, result: RunResult, gate: GateResult) -> None:
        return None

