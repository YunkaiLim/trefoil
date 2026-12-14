"""The durable job queue. Every operation is one SQLite transaction."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from trefoil import outcomes
from trefoil.cards import TaskCard
from trefoil.procs import ProcessIdentity
from trefoil.store import open_db, transaction
from trefoil.timeutil import Clock, from_iso, to_iso, utcnow

CANCELLED = "cancelled"
STOPPING = "cancellation requested"
AWAITING = "awaiting-approval"
QUEUED = "queued"
RUNNING = "running"
DONE = "done"
NEEDS_WORK = "needs-work"
FAILED = "failed"
STATES = (AWAITING, QUEUED, RUNNING, DONE, NEEDS_WORK, FAILED, CANCELLED)
FINAL_STATES = (DONE, NEEDS_WORK, FAILED, CANCELLED)


class InvalidTransition(ValueError):
    pass


class JobNotFound(LookupError):
    pass


@dataclass(frozen=True)
class Job:
    id: str
    seq: int
    card: TaskCard
    card_path: str
    lane: str
    role: str
    task_type: str
    resource_class: str
    state: str
    hold_reason: str
    attempts: int
    submitted_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    worker: ProcessIdentity | None
    child: ProcessIdentity | None
    heartbeat_at: datetime | None
    start_commit: str | None
    handoff_from: str | None
    result: dict[str, Any] | None
    evidence: list[dict[str, Any]] | None


@dataclass(frozen=True)
class QueueFacts:
    """What the scheduler may look at while a claim transaction is open."""

    running: Sequence[Job]
    queued: Sequence[Job]
    finished_runs: Callable[[str, datetime], list[tuple[datetime, datetime]]]

    def running_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for job in self.running:
            counts[job.resource_class] = counts.get(job.resource_class, 0) + 1
        return counts


@dataclass(frozen=True)
class Verdict:
    """The scheduler's answer for one queued job."""

    admit: bool
    reason: str = ""


@dataclass(frozen=True)
class Recovery:
    job_id: str
    action: str  # "requeued" | "failed" | "orphaned"
    detail: str


class JobQueue:
    def __init__(self, db_path: Path, clock: Clock = utcnow):
        self._db_path = Path(db_path)
        self._clock = clock

    # -- writing ---------------------------------------------------------

    def submit(self, card: TaskCard, role: str, card_path: str = "", handoff_from: str | None = None,
               requires_approval: bool = False) -> Job:
        job_id = uuid.uuid4().hex[:8]
        with open_db(self._db_path) as conn, transaction(conn):
            seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM jobs").fetchone()[0]
            conn.execute(
                "INSERT INTO jobs (id, seq, card_path, card_json, lane, role, task_type, resource_class,"
                " state, submitted_at, handoff_from) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    job_id,
                    seq,
                    card_path or card.source,
                    json.dumps(card.to_dict()),
                    card.lane,
                    role,
                    card.task_type,
                    card.resource_class,
                    AWAITING if requires_approval else QUEUED,
                    to_iso(self._clock()),
                    handoff_from,
                ),
            )
            return _job(conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())

    def cancel(self, prefix: str) -> Job:
        with open_db(self._db_path) as conn, transaction(conn):
            job = _job(_require(conn, prefix))
            if job.state == RUNNING:
                # Only the worker holding the Popen may signal this process.
                conn.execute("UPDATE jobs SET hold_reason=? WHERE id=?", (STOPPING, job.id))
            elif job.state in (QUEUED, AWAITING):
                conn.execute("UPDATE jobs SET state=?, finished_at=?, hold_reason='' WHERE id=?",
                             (CANCELLED, to_iso(self._clock()), job.id))
            else:
                raise InvalidTransition(f"{job.id} already finished")
            return _job(_require(conn, job.id))

    def retry(self, prefix: str, requires_approval: bool) -> Job:
        with open_db(self._db_path) as conn, transaction(conn):
            job = _job(_require(conn, prefix))
            if job.state not in (FAILED, NEEDS_WORK, CANCELLED):
                raise InvalidTransition(f"{job.id} cannot retry from {job.state}")
            conn.execute("DELETE FROM approvals WHERE job_id=?", (job.id,))
            conn.execute(
                "UPDATE jobs SET state=?, started_at=NULL, finished_at=NULL, heartbeat_at=NULL,"
                " worker_pid=NULL, worker_started=NULL, child_pid=NULL, child_started=NULL,"
                " result_json=NULL, evidence_json=NULL, start_commit=NULL, hold_reason='' WHERE id=?",
                (AWAITING if requires_approval else QUEUED, job.id),
            )
            return _job(_require(conn, job.id))

    def approve(self, prefix: str) -> Job:
        with open_db(self._db_path) as conn, transaction(conn):
            job = _job(_require(conn, prefix))
            if job.state != AWAITING:
                raise InvalidTransition(f"{job.id} is not awaiting approval")
            conn.execute("INSERT INTO approvals VALUES (?, ?)", (job.id, to_iso(self._clock())))
            conn.execute("UPDATE jobs SET state=?, hold_reason='' WHERE id=?", (QUEUED, job.id))
            return _job(_require(conn, job.id))

    def claim_next(self, decide: Callable[[Job, QueueFacts], Verdict], worker: ProcessIdentity,
                   approval_lanes: Sequence[str] = ()) -> Job | None:
        """Start the first queued job the scheduler admits, in descending priority then submit order.

        Jobs that are not admitted get their hold reason stored and do not block
        jobs behind them. Limits are judged inside the transaction, against the
        database, so concurrent workers cannot both take the last slot.
        """
        with open_db(self._db_path) as conn, transaction(conn):
            for lane in approval_lanes:
                conn.execute(
                    "UPDATE jobs SET state=?, hold_reason='' WHERE state=? AND lane=? "
                    "AND NOT EXISTS (SELECT 1 FROM approvals WHERE job_id=jobs.id)", (AWAITING, QUEUED, lane),
                )
            facts = QueueFacts(
                running=_jobs(conn, "SELECT * FROM jobs WHERE state = ? ORDER BY seq", (RUNNING,)),
                queued=_jobs(conn, "SELECT * FROM jobs WHERE state = ? ORDER BY seq", (QUEUED,)),
                finished_runs=lambda lane, since: _finished_runs(conn, lane, since),
            )
            holds = _holds(conn, self._clock())
            for job in sorted(facts.queued, key=lambda j: (-j.card.priority, j.seq)):
                if job.lane in holds:
                    verdict = Verdict(False, _out_message(job.lane, holds[job.lane]))
                else:
                    verdict = decide(job, facts)
                if not verdict.admit:
                    if verdict.reason != job.hold_reason:
                        conn.execute("UPDATE jobs SET hold_reason = ? WHERE id = ?", (verdict.reason, job.id))
                    continue
                now = to_iso(self._clock())
                conn.execute(
                    "UPDATE jobs SET state = ?, hold_reason = '', attempts = attempts + 1, started_at = ?,"
                    " finished_at = NULL, heartbeat_at = ?, worker_pid = ?, worker_started = ?,"
                    " child_pid = NULL, child_started = NULL, result_json = NULL, evidence_json = NULL"
                    " WHERE id = ?",
                    (RUNNING, now, now, worker.pid, worker.started, job.id),
                )
                return _job(conn.execute("SELECT * FROM jobs WHERE id = ?", (job.id,)).fetchone())
            return None

    def set_child(self, job_id: str, child: ProcessIdentity) -> None:
        self._update(job_id, "child_pid = ?, child_started = ?", (child.pid, child.started))

    def set_start_commit(self, job_id: str, commit: str | None) -> None:
        self._update(job_id, "start_commit = ?", (commit,))

    def heartbeat(self, job_ids: Sequence[str]) -> None:
        if not job_ids:
            return
        now = to_iso(self._clock())
        with open_db(self._db_path) as conn, transaction(conn):
            conn.executemany(
                "UPDATE jobs SET heartbeat_at = ? WHERE id = ? AND state = ?",
                [(now, job_id, RUNNING) for job_id in job_ids],
            )

    def finish(
        self,
        job_id: str,
        state: str,
        result: dict[str, Any] | None = None,
        evidence: list[dict[str, Any]] | None = None,
        *,
        outcome: outcomes.Outcome | None = None,
    ) -> Job:
        if state not in FINAL_STATES:
            raise ValueError(f"not a final state: {state}")
        with open_db(self._db_path) as conn, transaction(conn):
            if outcome is not None:
                current = _require(conn, job_id)
                if (current["state"] != RUNNING or current["attempts"] != outcome.attempt
                        or outcome.job_id != job_id or outcome.state != state):
                    raise ValueError("outcome does not match the running attempt")
                outcomes.insert(conn, outcome)
            conn.execute(
                "UPDATE jobs SET state = ?, finished_at = ?, result_json = ?, evidence_json = ?, hold_reason = ''"
                " WHERE id = ?",
                (
                    state,
                    to_iso(outcome.finished_at if outcome else self._clock()),
                    json.dumps(result) if result is not None else None,
                    json.dumps(evidence) if evidence is not None else None,
                    job_id,
                ),
            )
            return _job(_require(conn, job_id))

    def inspect_usage(self, compute):
        with open_db(self._db_path) as conn:
            conn.execute("BEGIN")
            return compute(QueueFacts(
                running=_jobs(conn, "SELECT * FROM jobs WHERE state=?", (RUNNING,)), queued=[],
                finished_runs=lambda lane, since: _finished_runs(conn, lane, since),
            ))

    def holds(self) -> dict[str, datetime]:
        with open_db(self._db_path) as conn:
            return _holds(conn, self._clock())

    def hold_lane(self, lane: str, until: datetime) -> None:
        """Hold new starts on ``lane`` until ``until`` (an existing later hold is kept).
        The governor uses this when an external task ends out of quota."""
        with open_db(self._db_path) as conn, transaction(conn):
            conn.execute(
                "INSERT INTO lane_holds VALUES (?, ?) ON CONFLICT(lane) DO UPDATE SET "
                "until_at = MAX(until_at, excluded.until_at)", (lane, to_iso(until)),
            )

    def exhausted(self, job: Job, until: datetime) -> None:
        with open_db(self._db_path) as conn, transaction(conn):
            conn.execute(
                "INSERT INTO lane_holds VALUES (?, ?) ON CONFLICT(lane) DO UPDATE SET "
                "until_at = MAX(until_at, excluded.until_at)", (job.lane, to_iso(until)),
            )
            conn.execute(
                "UPDATE jobs SET state=?, attempts=attempts-1, hold_reason=?, started_at=NULL,"
                " worker_pid=NULL, worker_started=NULL, child_pid=NULL, child_started=NULL, heartbeat_at=NULL"
                " WHERE id=? AND state=? AND attempts=?",
                (QUEUED, _out_message(job.lane, until), job.id, RUNNING, job.attempts),
            )

    def release(self, job_id: str, reason: str) -> None:
        """Put a running job back in the queue (the worker is stopping)."""
        with open_db(self._db_path) as conn, transaction(conn):
            conn.execute(
                "UPDATE jobs SET state = ?, hold_reason = ?, started_at = NULL, worker_pid = NULL,"
                " worker_started = NULL, child_pid = NULL, child_started = NULL, heartbeat_at = NULL"
                " WHERE id = ? AND state = ?",
                (QUEUED, reason, job_id, RUNNING),
            )

    def recover(self, is_alive: Callable[[ProcessIdentity | None], bool], max_attempts: int,
                takeover: ProcessIdentity | None = None) -> list[Recovery]:
        """Deal with jobs left ``running`` by a worker that no longer exists.

        Nothing is signalled here. A job whose agent process is still alive keeps
        its slot until that process exits by itself.
        """
        notes: list[Recovery] = []
        with open_db(self._db_path) as conn, transaction(conn):
            for job in _jobs(conn, "SELECT * FROM jobs WHERE state = ? ORDER BY seq", (RUNNING,)):
                if is_alive(job.worker):
                    continue
                if job.child is not None and is_alive(job.child):
                    notes.append(
                        Recovery(job.id, "orphaned", f"its worker is gone but agent process {job.child.pid} is still running")
                    )
                    continue
                if job.hold_reason == STOPPING:
                    conn.execute("UPDATE jobs SET state=?, finished_at=?, hold_reason='' WHERE id=?",
                                 (CANCELLED, to_iso(self._clock()), job.id))
                    notes.append(Recovery(job.id, CANCELLED, STOPPING))
                elif takeover and job.child is not None:
                    # Reserve the slot while the new owner checks evidence outside the transaction.
                    conn.execute("UPDATE jobs SET worker_pid=?, worker_started=?, heartbeat_at=? WHERE id=?",
                                 (takeover.pid, takeover.started, to_iso(self._clock()), job.id))
                    notes.append(Recovery(job.id, "checking", "orphan exited, checking evidence"))
                elif job.attempts >= max_attempts:
                    detail = f"worker exited during attempt {job.attempts} of {max_attempts}"
                    conn.execute(
                        "UPDATE jobs SET state = ?, finished_at = ?, result_json = ? WHERE id = ?",
                        (FAILED, to_iso(self._clock()), json.dumps({"error": detail}), job.id),
                    )
                    notes.append(Recovery(job.id, "failed", detail))
                else:
                    detail = f"re-queued: its worker exited during attempt {job.attempts}"
                    conn.execute(
                        "UPDATE jobs SET state = ?, hold_reason = ?, started_at = NULL, worker_pid = NULL,"
                        " worker_started = NULL, child_pid = NULL, child_started = NULL, heartbeat_at = NULL"
                        " WHERE id = ?",
                        (QUEUED, detail, job.id),
                    )
                    notes.append(Recovery(job.id, "requeued", detail))
        return notes

    # -- reading ---------------------------------------------------------

    def get(self, job_id: str) -> Job:
        """Look a job up by its id or by a unique prefix of it."""
        with open_db(self._db_path) as conn:
            return _job(_require(conn, job_id))

    def list(self, states: Sequence[str] | None = None) -> list[Job]:
        with open_db(self._db_path) as conn:
            if states:
                marks = ", ".join("?" for _ in states)
                return _jobs(conn, f"SELECT * FROM jobs WHERE state IN ({marks}) ORDER BY seq", tuple(states))
            return _jobs(conn, "SELECT * FROM jobs ORDER BY seq", ())

    def _update(self, job_id: str, assignments: str, values: tuple[Any, ...]) -> None:
        with open_db(self._db_path) as conn, transaction(conn):
            conn.execute(f"UPDATE jobs SET {assignments} WHERE id = ?", (*values, job_id))


def _require(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is not None:
        return row
    escaped = job_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = conn.execute("SELECT * FROM jobs WHERE id LIKE ? ESCAPE '\\'", (escaped + "%",)).fetchall()
    if len(rows) == 1:
        return rows[0]
    if not rows:
        raise JobNotFound(f"no job with id {job_id!r}")
    raise JobNotFound(f"job id {job_id!r} is ambiguous ({len(rows)} matches)")


def _finished_runs(conn: sqlite3.Connection, lane: str, since: datetime) -> list[tuple[datetime, datetime]]:
    rows = conn.execute(
        "SELECT started_at, finished_at FROM outcomes WHERE lane = ? AND finished_at >= ?",
        (lane, to_iso(since)),
    ).fetchall()
    return [(from_iso(row["started_at"]), from_iso(row["finished_at"])) for row in rows]


def _jobs(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> list[Job]:
    return [_job(row) for row in conn.execute(sql, params).fetchall()]


def _job(row: sqlite3.Row) -> Job:
    return Job(
        id=row["id"],
        seq=row["seq"],
        card=TaskCard.from_dict(json.loads(row["card_json"])),
        card_path=row["card_path"],
        lane=row["lane"],
        role=row["role"],
        task_type=row["task_type"],
        resource_class=row["resource_class"],
        state=row["state"],
        hold_reason=row["hold_reason"],
        attempts=row["attempts"],
        submitted_at=from_iso(row["submitted_at"]),
        started_at=_moment(row["started_at"]),
        finished_at=_moment(row["finished_at"]),
        worker=_identity(row["worker_pid"], row["worker_started"]),
        child=_identity(row["child_pid"], row["child_started"]),
        heartbeat_at=_moment(row["heartbeat_at"]),
        start_commit=row["start_commit"],
        handoff_from=row["handoff_from"],
        result=json.loads(row["result_json"]) if row["result_json"] else None,
        evidence=json.loads(row["evidence_json"]) if row["evidence_json"] else None,
    )


def _moment(text: str | None) -> datetime | None:
    return from_iso(text) if text else None


def _identity(pid: int | None, started: float | None) -> ProcessIdentity | None:
    if pid is None or started is None:
        return None
    return ProcessIdentity(pid=pid, started=started)


def _holds(conn, now):
    return {row["lane"]: from_iso(row["until_at"]) for row in conn.execute(
        "SELECT * FROM lane_holds WHERE until_at > ?", (to_iso(now),)
    )}


def _out_message(lane, until):
    return f"lane {lane} out until {until:%H:%M} UTC ({until:%Y-%m-%d})"
