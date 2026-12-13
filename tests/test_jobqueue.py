import os

import pytest

from trefoil import outcomes
from trefoil.jobqueue import DONE, FAILED, NEEDS_WORK, QUEUED, RUNNING, JobNotFound, JobQueue, Verdict
from trefoil.procs import ProcessIdentity

from conftest import make_card

ME = ProcessIdentity(pid=os.getpid(), started=1.0)
DEAD_WORKER = ProcessIdentity(pid=999_991, started=2.0)
CHILD = ProcessIdentity(pid=999_992, started=3.0)


def admit_all(job, facts):
    return Verdict(True)


def test_submit_stores_a_snapshot_of_the_card(queue):
    card = make_card(goal="First", resource_class="gpu-heavy", extra="task_type: render")
    job = queue.submit(card, role="builder", card_path="cards/first.md")
    assert job.state == QUEUED and job.attempts == 0
    assert (job.lane, job.role, job.task_type, job.resource_class) == ("claude", "builder", "render", "gpu-heavy")
    assert job.card == card
    assert queue.get(job.id).card_path == "cards/first.md"


def test_jobs_are_claimed_in_submit_order(queue):
    first = queue.submit(make_card(goal="one"), role="r")
    second = queue.submit(make_card(goal="two"), role="r")
    assert queue.claim_next(admit_all, ME).id == first.id
    assert queue.claim_next(admit_all, ME).id == second.id
    assert queue.claim_next(admit_all, ME) is None
    claimed = queue.get(first.id)
    assert claimed.state == RUNNING and claimed.attempts == 1 and claimed.worker == ME and claimed.started_at is not None


def test_a_held_job_records_why_and_does_not_block_jobs_behind_it(queue):
    heavy = queue.submit(make_card(goal="heavy", resource_class="gpu-heavy"), role="r")
    light = queue.submit(make_card(goal="light"), role="r")

    def decide(job, facts):
        return Verdict(False, "gpu-heavy limit reached (1/1 running)") if job.resource_class == "gpu-heavy" else Verdict(True)

    assert queue.claim_next(decide, ME).id == light.id
    held = queue.get(heavy.id)
    assert held.state == QUEUED and held.hold_reason == "gpu-heavy limit reached (1/1 running)"


def test_the_scheduler_sees_running_and_queued_jobs_inside_the_claim(queue):
    queue.submit(make_card(resource_class="gpu-heavy"), role="r")
    queue.submit(make_card(resource_class="gpu-heavy"), role="r")
    queue.submit(make_card(resource_class="light"), role="r")
    queue.claim_next(admit_all, ME)
    seen = {}

    def decide(job, facts):
        seen["running"] = facts.running_counts()
        seen["queued"] = len(facts.queued)
        return Verdict(False, "looking only")

    assert queue.claim_next(decide, ME) is None
    assert seen == {"running": {"gpu-heavy": 1}, "queued": 2}


def test_queue_survives_a_restart(config):
    first = JobQueue(config.db_path)
    job = first.submit(make_card(goal="persistent"), role="r")
    first.claim_next(lambda job, facts: Verdict(False, "machine is busy"), ME)
    del first
    reopened = JobQueue(config.db_path)
    stored = reopened.get(job.id)
    assert stored.card.goal == "persistent"
    assert stored.state == QUEUED and stored.hold_reason == "machine is busy"
    assert [item.id for item in reopened.list([QUEUED])] == [job.id]


def test_finish_stores_result_and_evidence(queue):
    job = queue.submit(make_card(), role="r")
    queue.claim_next(admit_all, ME)
    evidence = [{"kind": "file_exists", "description": "d", "passed": False, "detail": "missing: out.txt"}]
    finished = queue.finish(job.id, NEEDS_WORK, {"exit_code": 0}, evidence)
    assert finished.state == NEEDS_WORK and finished.finished_at is not None
    assert finished.evidence == evidence and finished.result == {"exit_code": 0}
    with pytest.raises(ValueError):
        queue.finish(job.id, RUNNING)


def test_get_accepts_a_unique_prefix(queue):
    job = queue.submit(make_card(), role="r")
    assert queue.get(job.id[:5]).id == job.id
    with pytest.raises(JobNotFound):
        queue.get("zzzzzz")
    with pytest.raises(JobNotFound):
        queue.get("%")


def test_release_puts_a_running_job_back(queue):
    job = queue.submit(make_card(), role="r")
    queue.claim_next(admit_all, ME)
    queue.release(job.id, "interrupted")
    released = queue.get(job.id)
    assert released.state == QUEUED and released.hold_reason == "interrupted" and released.worker is None
    assert queue.claim_next(admit_all, ME).attempts == 2


# -- recovery: jobs left running by a worker that no longer exists -----------


def alive_only(*identities):
    return lambda identity: identity in identities


def test_recover_requeues_a_job_whose_worker_and_agent_are_gone(queue):
    job = queue.submit(make_card(), role="r")
    queue.claim_next(admit_all, DEAD_WORKER)
    queue.set_child(job.id, CHILD)
    notes = queue.recover(alive_only(), max_attempts=2)
    assert [(note.job_id, note.action) for note in notes] == [(job.id, "requeued")]
    recovered = queue.get(job.id)
    assert recovered.state == QUEUED and recovered.worker is None and recovered.child is None
    assert "re-queued" in recovered.hold_reason


def test_recover_keeps_the_slot_while_the_agent_process_is_still_alive(queue):
    job = queue.submit(make_card(resource_class="gpu-heavy"), role="r")
    queue.claim_next(admit_all, DEAD_WORKER)
    queue.set_child(job.id, CHILD)
    notes = queue.recover(alive_only(CHILD), max_attempts=2)
    assert [(note.job_id, note.action) for note in notes] == [(job.id, "orphaned")]
    assert queue.get(job.id).state == RUNNING  # still counts against the gpu-heavy limit
    # once the agent process has exited by itself, the job is re-queued
    assert queue.recover(alive_only(), max_attempts=2)[0].action == "requeued"


def test_recover_leaves_jobs_of_a_live_worker_alone(queue):
    job = queue.submit(make_card(), role="r")
    queue.claim_next(admit_all, ME)
    assert queue.recover(alive_only(ME), max_attempts=2) == []
    assert queue.get(job.id).state == RUNNING


def test_recover_fails_a_job_after_its_last_attempt(queue):
    job = queue.submit(make_card(), role="r")
    queue.claim_next(admit_all, DEAD_WORKER)
    queue.recover(alive_only(), max_attempts=2)
    queue.claim_next(admit_all, DEAD_WORKER)
    notes = queue.recover(alive_only(), max_attempts=2)
    assert notes[0].action == "failed"
    failed = queue.get(job.id)
    assert failed.state == FAILED and "attempt 2 of 2" in failed.result["error"]


def test_outcomes_are_recorded_and_summarized(config, queue, clock):
    from datetime import timedelta

    for index, (lane, passed) in enumerate([("claude", True), ("claude", False), ("codex", True)]):
        outcomes.record(
            config.db_path,
            outcomes.Outcome(
                job_id=f"job{index}", attempt=1, lane=lane, role="builder", task_type="bugfix", model="m1",
                state=DONE if passed else NEEDS_WORK, passed=passed,
                started_at=clock.now, finished_at=clock.now + timedelta(minutes=6),
            ),
        )
    stored = outcomes.list_outcomes(config.db_path)
    assert len(stored) == 3 and stored[0].duration_s == 360.0 and stored[0].quota_minutes == 6.0
    summary = outcomes.summarize(config.db_path)
    assert [(item.lane, item.role, item.task_type, item.runs, item.passed, item.total_minutes) for item in summary] == [
        ("claude", "builder", "bugfix", 2, 1, 12.0),
        ("codex", "builder", "bugfix", 1, 1, 6.0),
    ]
