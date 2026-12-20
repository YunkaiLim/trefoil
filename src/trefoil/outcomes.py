"""Outcome records: what happened per lane, role and task type. v1 records; routing comes later."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from trefoil.store import open_db, transaction
from trefoil.timeutil import from_iso, to_iso


@dataclass(frozen=True)
class Outcome:
    job_id: str
    attempt: int
    lane: str
    role: str
    task_type: str
    model: str
    state: str
    passed: bool  # every evidence check passed
    started_at: datetime
    finished_at: datetime
    tokens_used: int | None = None

    @property
    def duration_s(self) -> float:
        return max(0.0, (self.finished_at - self.started_at).total_seconds())

    @property
    def quota_minutes(self) -> float:
        """Quota used, in the unit quota windows are budgeted in (agent run minutes)."""
        return self.duration_s / 60.0


@dataclass(frozen=True)
class OutcomeSummary:
    lane: str
    role: str
    task_type: str
    runs: int
    passed: int
    total_minutes: float


def record(db_path: Path, outcome: Outcome) -> None:
    with open_db(db_path) as conn, transaction(conn):
        insert(conn, outcome)


def insert(conn: sqlite3.Connection, outcome: Outcome) -> None:
    """Record an attempt inside the caller's transaction."""
    conn.execute(
        "INSERT INTO outcomes (job_id, attempt, lane, role, task_type, model, state, passed,"
        " started_at, finished_at, duration_s, quota_minutes, tokens_used) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            outcome.job_id,
            outcome.attempt,
            outcome.lane,
            outcome.role,
            outcome.task_type,
            outcome.model,
            outcome.state,
            int(outcome.passed),
            to_iso(outcome.started_at),
            to_iso(outcome.finished_at),
            outcome.duration_s,
            outcome.quota_minutes,
            outcome.tokens_used,
        ),
    )


def list_outcomes(db_path: Path) -> list[Outcome]:
    with open_db(db_path) as conn:
        rows = conn.execute("SELECT * FROM outcomes ORDER BY id").fetchall()
    return [
        Outcome(
            job_id=row["job_id"],
            attempt=row["attempt"],
            lane=row["lane"],
            role=row["role"],
            task_type=row["task_type"],
            model=row["model"],
            state=row["state"],
            passed=bool(row["passed"]),
            started_at=from_iso(row["started_at"]),
            tokens_used=row["tokens_used"],
            finished_at=from_iso(row["finished_at"]),
        )
        for row in rows
    ]


def summarize(db_path: Path) -> list[OutcomeSummary]:
    with open_db(db_path) as conn:
        rows = conn.execute(
            "SELECT lane, role, task_type, COUNT(*) AS runs, SUM(passed) AS passed,"
            " SUM(quota_minutes) AS minutes FROM outcomes GROUP BY lane, role, task_type"
            " ORDER BY lane, role, task_type"
        ).fetchall()
    return [
        OutcomeSummary(row["lane"], row["role"], row["task_type"], row["runs"], row["passed"] or 0, row["minutes"] or 0.0)
        for row in rows
    ]
