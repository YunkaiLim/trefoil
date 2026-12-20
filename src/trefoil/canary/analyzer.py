"""Score samples, keep them per model, and report means with confidence intervals against history."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from trefoil.canary import stats
from trefoil.canary.tasks import DEFAULT_SEED, TASKS, AnswerError, CanaryTask
from trefoil.config import ConfigError
from trefoil.store import open_db, transaction
from trefoil.timeutil import Clock, to_iso, utcnow

ANSWER_LIMIT = 2000  # characters of each raw answer that are kept


@dataclass(frozen=True)
class CanarySettings:
    samples: int = 5
    min_samples: int = 5
    confidence: float = 0.95
    seed: int = DEFAULT_SEED
    timeout_seconds: int = 600
    confirm_over: int = 10

    @classmethod
    def from_table(cls, table: Mapping[str, Any]) -> CanarySettings:
        problems = [f"[canary] unknown key '{key}'" for key in table if key not in cls.__dataclass_fields__]
        values: dict[str, Any] = {}
        for key, value in table.items():
            if key not in cls.__dataclass_fields__:
                continue
            if key == "confidence":
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.5 <= value < 1:
                    problems.append("[canary] confidence must be a number from 0.5 to below 1")
                else:
                    values[key] = float(value)
            elif isinstance(value, bool) or not isinstance(value, int) or value < (0 if key == "seed" else 1):
                problems.append(f"[canary] {key} must be a whole number of at least {0 if key == 'seed' else 1}")
            else:
                values[key] = value
        if problems:
            raise ConfigError(problems)
        return cls(**values)


@dataclass(frozen=True)
class Sample:
    answer: str
    valid: bool
    score: float
    note: str = ""


def score_answer(task: CanaryTask, text: str, seed: int = DEFAULT_SEED) -> Sample:
    """One raw model reply, scored. A reply that is not a usable answer scores 0 and says why."""
    try:
        answer = task.parse(text)
    except AnswerError as exc:
        return Sample(text[-ANSWER_LIMIT:], False, 0.0, str(exc))
    return Sample(json.dumps(answer, sort_keys=True), True, task.score(answer, seed))


@dataclass(frozen=True)
class Run:
    id: int
    task: str
    model: str
    source: str
    settings: dict[str, Any]
    seed: int
    recorded_at: str
    scores: tuple[float, ...]
    invalid: int

    def interval(self, confidence: float) -> stats.Interval:
        return stats.mean_interval(self.scores, confidence)


@dataclass(frozen=True)
class Line:
    """One row of the report: the latest run of a model on a task, against that model's earlier runs."""

    task: str
    model: str
    run_id: int
    current: stats.Interval
    invalid: int
    baseline: stats.Interval
    baseline_runs: int
    verdict: str


class History:
    def __init__(self, db_path: Path, clock: Clock = utcnow) -> None:
        self.db_path = Path(db_path)
        self.clock = clock

    def record(self, task: str, model: str, source: str, settings: Mapping[str, Any], seed: int, samples: Sequence[Sample]) -> int:
        with open_db(self.db_path) as conn, transaction(conn):
            cursor = conn.execute(
                "INSERT INTO canary_runs (task, model, source, settings_json, seed, recorded_at) VALUES (?, ?, ?, ?, ?, ?)",
                (task, model, source, json.dumps(dict(settings), sort_keys=True), seed, to_iso(self.clock())),
            )
            run_id = int(cursor.lastrowid)
            conn.executemany(
                "INSERT INTO canary_samples (run_id, idx, valid, score, answer, note) VALUES (?, ?, ?, ?, ?, ?)",
                [(run_id, index, int(sample.valid), sample.score, sample.answer, sample.note) for index, sample in enumerate(samples)],
            )
        return run_id

    def runs(self, model: str | None = None, task: str | None = None) -> list[Run]:
        """Runs in the order they were recorded."""
        with open_db(self.db_path) as conn:
            rows = conn.execute("SELECT * FROM canary_runs ORDER BY id").fetchall()
            samples = conn.execute("SELECT run_id, valid, score FROM canary_samples ORDER BY run_id, idx").fetchall()
        by_run: dict[int, list[tuple[int, float]]] = {}
        for row in samples:
            by_run.setdefault(row["run_id"], []).append((row["valid"], row["score"]))
        runs = []
        for row in rows:
            if (model is not None and row["model"] != model) or (task is not None and row["task"] != task):
                continue
            values = by_run.get(row["id"], [])
            runs.append(
                Run(
                    id=row["id"],
                    task=row["task"],
                    model=row["model"],
                    source=row["source"],
                    settings=json.loads(row["settings_json"]),
                    seed=row["seed"],
                    recorded_at=row["recorded_at"],
                    scores=tuple(score for _, score in values),
                    invalid=sum(1 for valid, _ in values if not valid),
                )
            )
        return runs

    def baseline(self, model: str, tag: str = "") -> None:
        """Reset the comparison pool or freeze each task's latest run, retaining history."""
        with open_db(self.db_path) as conn, transaction(conn):
            latest = conn.execute("SELECT COALESCE(MAX(id), 0) FROM canary_runs WHERE model=?", (model,)).fetchone()[0]
            conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)",
                         ("baseline:" + model, json.dumps({"boundary": latest, "tag": tag})))

    def report(self, settings: CanarySettings, model: str | None = None) -> list[Line]:
        """For every model and task: the latest run compared with all earlier runs of that model.

        Earlier runs are pooled, so one bad run in the past does not become the yardstick,
        and one bad run now is only called a regression when its interval clears the pool's.
        """
        with open_db(self.db_path) as conn:
            baselines = {row["key"][9:]: json.loads(row["value"]) for row in conn.execute(
                "SELECT * FROM meta WHERE key LIKE 'baseline:%'")}
            legacy = conn.execute("SELECT value FROM meta WHERE key='canary_v1_end'").fetchone()
            cutoff = int(legacy[0]) if legacy else 0
        grouped: dict[tuple[str, str], list[Run]] = {}
        for run in self.runs(model=model):
            boundary = baselines.get(run.model, {})
            if run.id <= cutoff or (not boundary.get("tag") and run.id <= boundary.get("boundary", 0)):
                continue
            grouped.setdefault((run.model, run.task), []).append(run)
        order = {task.id: index for index, task in enumerate(TASKS)}
        lines = []
        for (run_model, task), runs in sorted(grouped.items(), key=lambda item: (item[0][0], order.get(item[0][1], 99))):
            latest, earlier = runs[-1], runs[:-1]
            boundary = baselines.get(run_model, {})
            earlier = [run for run in earlier if run.seed == latest.seed]
            if boundary.get("tag"):
                earlier = [run for run in earlier if run.id <= boundary["boundary"]][-1:] if latest.id > boundary["boundary"] else []
            current = latest.interval(settings.confidence)
            pooled = stats.mean_interval([score for run in earlier for score in run.scores], settings.confidence)
            lines.append(
                Line(task, run_model, latest.id, current, latest.invalid, pooled, len(earlier), stats.compare(current, pooled, settings.min_samples))
            )
        return lines
