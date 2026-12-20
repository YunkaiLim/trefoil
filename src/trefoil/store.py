"""SQLite state: connection settings and schema. All DDL lives here."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from trefoil.config import STATE_DIR

SCHEMA_VERSION = 8

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL UNIQUE,
    card_path TEXT NOT NULL,
    card_json TEXT NOT NULL,
    lane TEXT NOT NULL,
    role TEXT NOT NULL,
    task_type TEXT NOT NULL,
    resource_class TEXT NOT NULL,
    state TEXT NOT NULL,
    hold_reason TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    submitted_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    worker_pid INTEGER,
    worker_started REAL,
    child_pid INTEGER,
    child_started REAL,
    heartbeat_at TEXT,
    start_commit TEXT,
    handoff_from TEXT,
    result_json TEXT,
    evidence_json TEXT
);
CREATE INDEX IF NOT EXISTS jobs_state_seq ON jobs (state, seq);

CREATE TABLE IF NOT EXISTS outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    lane TEXT NOT NULL,
    role TEXT NOT NULL,
    task_type TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL,
    passed INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    duration_s REAL NOT NULL,
    quota_minutes REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS outcomes_lane_finished ON outcomes (lane, finished_at);

CREATE TABLE IF NOT EXISTS approvals (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id),
    approved_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lane_holds (
    lane TEXT PRIMARY KEY,
    until_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tools (
    name TEXT PRIMARY KEY,
    signature TEXT NOT NULL UNIQUE,
    domain TEXT NOT NULL,
    classification TEXT NOT NULL,
    state TEXT NOT NULL,
    definition_json TEXT NOT NULL,
    replay_passed INTEGER NOT NULL DEFAULT 0,
    occurrences INTEGER NOT NULL DEFAULT 0,
    sessions INTEGER NOT NULL DEFAULT 0,
    vendors_json TEXT NOT NULL DEFAULT '[]',
    models_json TEXT NOT NULL DEFAULT '{}',
    tokens_before INTEGER NOT NULL DEFAULT 0,
    tokens_after INTEGER NOT NULL DEFAULT 0,
    definition_tokens INTEGER NOT NULL DEFAULT 0,
    uses INTEGER NOT NULL DEFAULT 0,
    last_used_at TEXT,
    last_seen_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS canary_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task TEXT NOT NULL,
    model TEXT NOT NULL,
    source TEXT NOT NULL,
    settings_json TEXT NOT NULL DEFAULT '{}',
    seed INTEGER NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS canary_runs_model_task ON canary_runs (model, task, id);

CREATE TABLE IF NOT EXISTS canary_samples (
    run_id INTEGER NOT NULL REFERENCES canary_runs (id),
    idx INTEGER NOT NULL,
    valid INTEGER NOT NULL,
    score REAL NOT NULL,
    answer TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (run_id, idx)
);
"""


def connect(path: Path) -> sqlite3.Connection:
    """Open the state database, creating it and its schema when needed.

    Connections are cheap and short-lived: open one per operation and close it,
    so threads and several ``trefoil`` processes never share a connection.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.name == STATE_DIR:
        ignore = path.parent / ".gitignore"
        if not ignore.exists():
            try:
                with ignore.open("x", encoding="utf-8") as stream:
                    stream.write("*\n")
            except FileExistsError:  # another worker created it
                pass
    conn = sqlite3.connect(path, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        conn.close()
        raise RuntimeError(
            f"state database has schema version {version}, newer than this Trefoil understands ({SCHEMA_VERSION})"
        )
    if version == SCHEMA_VERSION:
        return
    # Recheck under the writer lock in case another worker migrated first.
    conn.executescript("BEGIN IMMEDIATE;" + _SCHEMA)
    try:
        if "tokens_used" not in {row[1] for row in conn.execute("PRAGMA table_info(outcomes)")}:
            conn.execute("ALTER TABLE outcomes ADD COLUMN tokens_used INTEGER")
        if version < 8:
            conn.execute("INSERT OR IGNORE INTO meta SELECT 'canary_v1_end', COALESCE(MAX(id),0) FROM canary_runs")
        if version < 7:
            from trefoil.crystallizer.classify import classify
            import json
            for row in conn.execute("SELECT name, definition_json FROM tools WHERE classification='read-only'"):
                definition = json.loads(row["definition_json"])
                if classify(definition["steps"])[0] == "write":
                    definition["classification"] = "write"
                    conn.execute("UPDATE tools SET classification='write', definition_json=?, "
                                 "state=CASE WHEN state='enabled' THEN 'proposed' ELSE state END WHERE name=?",
                                 (json.dumps(definition), row["name"]))
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


@contextmanager
def open_db(path: Path) -> Iterator[sqlite3.Connection]:
    with closing(connect(path)) as conn:
        yield conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """A write transaction that takes the write lock up front."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
