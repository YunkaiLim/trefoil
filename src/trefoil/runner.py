"""The worker behind ``trefoil run``: claim admissible jobs, run the agent, run the gate, record."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import timedelta

from trefoil import handoff, outcomes, projectmap
from trefoil.adapters.base import AgentAdapter, RunRequest, RunResult
from trefoil.cards import CardError, load_card
from trefoil.config import Config, ConfigError, load_extension_table
from trefoil.gate import GateContext, GateResult, evaluate
from trefoil.gitutil import changed_paths, head_commit
from trefoil.hardware.base import HardwareBackend, HardwareReading
from trefoil.jobqueue import AWAITING, CANCELLED, STOPPING, DONE, FAILED, NEEDS_WORK, QUEUED, Job, JobQueue, QueueFacts, Verdict
from trefoil.locks import load_lock_specs, read_locks
from trefoil.procs import ProcessIdentity, is_alive
from trefoil.prompts import build_prompt
from trefoil.resources import Demands, check, load_resource_settings, parse_resources
from trefoil.seats import load_seats
from trefoil.quota import QuotaState, estimate_minutes, overlap_minutes, window_bounds
from trefoil.scheduler import JobView, Snapshot, cap_reasons, decide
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
    orphans: int = 0

    @property
    def all_done(self) -> bool:
        return all(state == DONE for state in self.finished.values())


class _Cancellation(threading.Event):
    """The adapter polls this in its own worker, never from the cancel command."""

    def __init__(self, stop, queue, job_id):
        super().__init__()
        self.stop, self.queue, self.job_id = stop, queue, job_id

    def is_set(self):
        return self.stop.is_set() or self.queue.get(self.job_id).hold_reason == STOPPING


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
        # declared slots and locks (card ``resources``) and the owner's hard limits, read once
        self._resource_settings = load_resource_settings(config)
        self._lock_specs = load_lock_specs(config)
        self._hard_limits = load_seats(config).hard_limits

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
                self._recover(summary)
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
                    state = future.result()
                    if state != QUEUED:
                        summary.finished[job.id] = state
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
        summary.held = [
            (job.id, f"awaiting-approval: trefoil approve {job.id}" if job.state == AWAITING else job.hold_reason)
            for job in self.queue.list([QUEUED, AWAITING])
        ]
        return summary

    def claim(self) -> Job | None:
        """One admission pass: start the first queued job the scheduler admits."""
        reading = self.backend.read()
        usage = self._vendor_usage()
        cache: dict[str, object] = {}

        def verdict(job: Job, facts: QueueFacts) -> Verdict:
            running = [self._view(other) for other in facts.running]
            caps = cap_reasons(self._view(job), running, self.config, self._clock(), facts.finished_runs)
            if caps:
                return Verdict(False, caps[0])  # the first binding cap, as before
            held = self._resource_reasons(job, facts, cache)
            if held:
                return Verdict(False, held[0])
            if "snapshot" not in cache:
                cache["snapshot"] = self._snapshot(facts, reading, usage)
            admission = decide(self._view(job), cache["snapshot"], self.config)  # type: ignore[arg-type]
            return Verdict(admission.admit, admission.summary)

        approval = [name for name, lane in self.config.lanes.items() if lane.requires_approval]
        return self.queue.claim_next(verdict, self._identity, approval)

    def _resource_reasons(self, job: Job, facts: QueueFacts, cache: dict[str, object]) -> tuple[str, ...]:
        """The card's declared slots and locks (``resources``) against the running jobs' and
        the lock files: an engine slot or lock serialises the jobs that declare it. Declared
        RAM and VRAM amounts are left to the resource-class estimates of ``scheduler.decide``."""
        demands = _slots_and_locks(job)
        if not demands.slots and not demands.locks:
            return ()
        if "locks" not in cache:
            cache["locks"] = read_locks(self._lock_specs, self._clock())
        running = [_slots_and_locks(other) for other in facts.running]
        fit = check(demands, running, None, [], cache["locks"], self.config.thresholds,  # type: ignore[arg-type]
                    settings=self._resource_settings)
        return fit.reasons

    def _recover(self, summary: RunSummary) -> None:
        notes = self.queue.recover(is_alive, self.config.max_attempts, self._identity)
        summary.orphans = sum(note.action == "orphaned" for note in notes)
        for note in notes:
            self._log(f"{note.job_id} {note.action}: {note.detail}")
            if note.action != "checking":
                continue
            job = self.queue.get(note.job_id)
            gate = evaluate(job.card.done_when, GateContext(self.config.root, job.start_commit, self.config.state_dir))
            directory = self.config.job_dir(job.id)
            try:
                directory.mkdir(parents=True, exist_ok=True)
                (directory / "evidence.json").write_text(json.dumps(gate.to_list(), indent=2), encoding="utf-8")
            except OSError as exc:
                self._log(f"{job.id} cannot save evidence file: {exc}")
            if self.queue.get(job.id).hold_reason == STOPPING:
                state = CANCELLED
            elif gate.passed:
                state = DONE
            elif job.attempts < self.config.max_attempts:
                self.queue.release(job.id, "re-queued: orphan evidence did not pass")
                continue
            else:
                state = NEEDS_WORK
            finished = self._finish(job, state, {"recovered": True, "exit_code": None}, gate.to_list())
            summary.finished[job.id] = state
            self._follow_up(finished, RunResult(exit_code=None), gate)

    # -- scheduling inputs -------------------------------------------------

    def _view(self, job: Job) -> JobView:
        return JobView(
            id=job.id,
            lane=job.lane,
            resource_class=job.resource_class,
            window_policy=job.card.quota.window_policy,
            estimate_minutes=estimate_minutes(job.card.quota, self.config.lane(job.lane)),
            started_at=job.started_at,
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
        states = lane_usage(self.config, facts, now, usage)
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

        prompt = build_prompt(job.card, job.role, self.extra_prompt_sections(job), hard_limits=self._hard_limits)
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
            cancel=_Cancellation(cancel, self.queue, job.id),
        )
        result = adapter.run(request, on_spawn=lambda pid: self._note_child(job.id, pid))
        if self.queue.get(job.id).hold_reason == STOPPING:
            self._finish(job, CANCELLED, {"error": "cancelled by user"}, None)
            return CANCELLED
        if result.cancelled:
            self.queue.release(job.id, "interrupted: the worker was stopped; it will run again")
            return RELEASED

        result_doc = {
            "exit_code": result.exit_code,
            "model": result.model or lane.model,
            "tokens_used": result.tokens_used,
            "timed_out": result.timed_out,
            "duration_s": round(result.duration_s, 3),
            "error": result.error,
            "final_text": result.final_text[-_FINAL_TEXT_LIMIT:],
        }
        if not result.ok:
            diagnostic = "\n".join((result.error, result.diagnostics, result.final_text)).casefold()
            if not result.timed_out and any(p.casefold() in diagnostic for p in lane.exhaustion_patterns):
                now = self._clock()
                if lane.quota and lane.cooldown_minutes is None:
                    until = window_bounds(lane.quota, now)[1]
                else:
                    until = now + timedelta(minutes=lane.cooldown_minutes or 15)
                self.queue.exhausted(job, until)
                self._log(f"lane {job.lane} out until {until:%H:%M} UTC")
                return QUEUED
            if not result_doc["error"]:
                result_doc["error"] = f"agent run failed with exit code {result.exit_code}"
            self._finish(job, FAILED, result_doc, None, result.final_text)
            return FAILED

        gate = evaluate(job.card.done_when, GateContext(root=root, start_commit=start_commit, state_dir=self.config.state_dir))
        (job_dir / "evidence.json").write_text(json.dumps(gate.to_list(), indent=2), encoding="utf-8")
        state = DONE if gate.passed else NEEDS_WORK
        finished = self._finish(job, state, result_doc, gate.to_list(), result.final_text)
        self._follow_up(finished, result, gate)
        return state

    def _follow_up(self, finished: Job, result: RunResult, gate: GateResult) -> None:
        try:
            self.after_job(finished, result, gate)
        except Exception as exc:
            # The outcome is committed. A broken next card cannot undo it.
            self._log(f"{finished.id} handoff not queued: {type(exc).__name__}: {exc}")

    def _finish(self, job: Job, state: str, result: dict, evidence: list | None, final_text: str = "") -> Job:
        lane = self.config.lane(job.lane)
        now = self._clock()
        outcome = outcomes.Outcome(
            job_id=job.id, attempt=job.attempts, lane=job.lane, role=job.role,
            task_type=job.task_type, model=result.get("model") or (lane.model if lane else ""),
            tokens_used=result.get("tokens_used"),
            state=state, passed=state == DONE,
            started_at=job.started_at or now, finished_at=now,
        )
        finished = self.queue.finish(job.id, state, result, evidence, outcome=outcome)
        self._write_handoff(finished, final_text)
        return finished

    def _note_child(self, job_id: str, pid: int) -> None:
        identity = ProcessIdentity.of(pid)
        if identity is not None:
            self.queue.set_child(job_id, identity)

    # -- handoffs ------------------------------------------------------------

    def _write_handoff(self, job: Job, final_text: str) -> None:
        """Every finished job leaves a packet, whatever its state."""
        try:
            changes = ""
            if job.start_commit:
                paths, error = changed_paths(self.config.root, job.start_commit, self.config.state_dir)
                changes = "unavailable" if error else json.dumps(paths, ensure_ascii=False)
            packet = handoff.build_packet(
                changes=changes,
                job=job.id,
                goal=job.card.goal,
                card=job.card_path,
                lane=job.lane,
                role=job.role,
                state=job.state,
                created=job.finished_at or self._clock(),
                commit=head_commit(self.config.root),
                final_text=final_text,
                evidence=job.evidence,
                error=(job.result or {}).get("error", ""),
            )
            handoff.write_packet(handoff.packet_path(self.config.job_dir(job.id)), packet)
        except Exception as exc:  # a packet that cannot be written must not change the job's result
            self._log(f"{job.id} handoff packet not written: {type(exc).__name__}: {exc}")

    def extra_prompt_sections(self, job: Job) -> tuple[tuple[str, str], ...]:
        """The previous task's packet and the project-map slices the card asks for.
        Nothing from any earlier agent's transcript is ever added."""
        sections: list[tuple[str, str]] = []
        if job.handoff_from:
            path = handoff.packet_path(self.config.job_dir(job.handoff_from))
            try:
                sections.append(("Handoff from the previous task", handoff.for_prompt(handoff.read_packet(path))))
            except handoff.PacketError as exc:
                self._log(f"{job.id} handoff packet of {job.handoff_from} not used: {'; '.join(exc.problems)}")
                sections.append(
                    ("Handoff from the previous task", f"The packet of job {job.handoff_from} could not be read. Check the repository state yourself.")
                )
        if job.card.context:
            sections.append(("Project map", self._map_slices(job)))
        return tuple(sections)

    def _map_slices(self, job: Job) -> str:
        names = list(job.card.context)
        try:
            settings = projectmap.MapSettings.from_table(load_extension_table(self.config.root, "map"))
            project_map = projectmap.load_map(self.config.root, settings)
        except (projectmap.MapError, ConfigError) as exc:
            self._log(f"{job.id} project map not used: {exc}")
            project_map = None
        if project_map is None:
            return "No readable project map was found (create one with `trefoil map build`). Requested: " + ", ".join(names)
        chosen, missing = project_map.select(names)
        selected = projectmap.ProjectMap("", tuple(chosen))
        parts = []
        for item in projectmap.status(self.config.root, selected, settings.path):
            prefix = ""
            if item.state == "stale":
                prefix = "STALE: changed since verification: " + ", ".join(item.changed) + "\n"
            elif item.state == "unknown":
                prefix = f"Unverified: {item.detail}\n"
            parts.append(prefix + projectmap.slice_text([item.section]))
        text = "\n\n".join(parts)
        if missing:
            self._log(f"{job.id} project map has no section or layer named: {', '.join(missing)}")
            text += ("\n\n" if text else "") + "Not in the project map: " + ", ".join(missing)
        return text

    def after_job(self, job: Job, result: RunResult, gate: GateResult) -> None:
        """A job that is done hands its packet to the card named in ``handoff_to``."""
        if job.state != DONE or not job.card.handoff_to:
            return
        path = handoff.resolve_next_card(self.config.root, job.card_path, job.card.handoff_to)
        try:
            card = load_card(path)
        except CardError as exc:
            self._log(f"{job.id} handoff not queued: {path}: {'; '.join(exc.problems)}")
            return
        lane = self.config.lane(card.lane)
        if lane is None:
            self._log(f"{job.id} handoff not queued: {path}: unknown lane {card.lane!r}")
            return
        try:
            shown = path.resolve().relative_to(self.config.root.resolve()).as_posix()
        except ValueError:
            shown = str(path)
        following = self.queue.submit(card, role=card.role or lane.role, card_path=shown, handoff_from=job.id,
                                      requires_approval=lane.requires_approval)
        self._log(f"{job.id} handed off to {following.id}: {card.goal}")


def _slots_and_locks(job: Job) -> Demands:
    demands, _ = parse_resources(job.card.resources)  # validated when the card was parsed
    return demands.without_amounts()


def lane_usage(config, facts, now, usage):
    states: dict[str, QuotaState] = {}
    for name, lane in config.lanes.items():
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

    return states
