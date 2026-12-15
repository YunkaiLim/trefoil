"""The crew channel (REQUIREMENTS "v1.2 owner requirements" 2, CREW.md section 2): one place
where every lane says what it is busy with and how far it is, where lanes can ask, answer and
flag each other, and which the owner can read on a phone.

Posts are lines of ``.trefoil/channel.jsonl``. A lane posts with ``trefoil channel post``; the
governor posts what it saw itself (a task released, a task finished), marked ``by: governor``.
The board puts the two side by side, lane by lane, and says where they disagree: a lane that
says it is done while the governor recorded the task as failed, a lane that says it is busy on
a task that already ended, a busy lane that has said nothing for a while. That is the mutual
check: what a lane claims is always shown next to what was measured.

The page is one self-contained HTML file (no script, no network, light and dark). It can be
written to a file the owner syncs to the phone, or served read-only by ``serve`` (loopback by
default). Nothing here touches the queue or a process."""

from __future__ import annotations

import hashlib
import hmac
import html
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from trefoil import ledger
from trefoil.config import Config, ConfigError, load_extension_table
from trefoil.crystallizer.redact import redact
from trefoil.timeutil import from_iso, to_iso

CHANNEL_FILE = "channel.jsonl"
GOVERNOR_LOG = "governor.jsonl"
KINDS = ("status", "note", "ask", "answer", "flag")
STATES = ("busy", "idle", "blocked", "waiting", "done")
GOVERNOR = "governor"
OWNER = "owner"
TEXT_LIMIT = 500
READ_LIMIT = 2000  # newest posts read for the board
_LOOPBACK = ("127.0.0.1", "localhost", "::1")
_KEYS = {"stale_minutes", "page_posts", "refresh_seconds", "auto_post", "port"}


class ChannelError(ValueError):
    def __init__(self, problems: Sequence[str] | str):
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class ChannelSettings:
    """``[channel]`` in ``trefoil.toml``."""

    stale_minutes: int = 30  # a busy lane silent for longer is marked
    page_posts: int = 40  # recent posts on the page
    refresh_seconds: int = 30  # the page reloads itself this often; 0 turns that off
    auto_post: bool = True  # the governor posts releases and finishes
    port: int = 8737


def settings_from_table(table: Mapping[str, Any]) -> ChannelSettings:
    problems = [f"[channel] unknown key: {key}" for key in sorted(set(table) - _KEYS)]
    values: dict[str, Any] = {}
    for key, low, high in (("stale_minutes", 1, 10080), ("page_posts", 1, 500), ("refresh_seconds", 0, 3600),
                           ("port", 1, 65535)):
        value = table.get(key, getattr(ChannelSettings, key))
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            problems.append(f"[channel] {key} must be a whole number from {low} to {high}")
            continue
        values[key] = value
    auto_post = table.get("auto_post", True)
    if not isinstance(auto_post, bool):
        problems.append("[channel] auto_post must be true or false")
    if problems:
        raise ConfigError(problems)
    return ChannelSettings(auto_post=auto_post, **values)


def load_settings(config: Config) -> ChannelSettings:
    return settings_from_table(load_extension_table(config.root, "channel"))


# -- posts -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Post:
    id: str
    at: datetime
    lane: str  # who the post is about: the lane that spoke, or the lane the governor saw
    kind: str = "status"
    state: str = ""  # for a status: busy | idle | blocked | waiting | done
    task: str = ""
    progress: int | None = None  # percent, as the lane reports it
    text: str = ""
    to: str = ""  # the lane an ask, answer or flag is for
    re: str = ""  # the post it answers or flags
    by: str = ""  # governor | owner | "" (the lane itself)

    def to_dict(self) -> dict[str, Any]:
        row: dict[str, Any] = {"id": self.id, "at": to_iso(self.at), "lane": self.lane, "kind": self.kind}
        for key in ("state", "task", "text", "to", "re", "by"):
            if getattr(self, key):
                row[key] = getattr(self, key)
        if self.progress is not None:
            row["progress"] = self.progress
        return row


def post(state_dir: Path, *, at: datetime, lane: str, kind: str = "status", state: str = "", task: str = "",
         progress: int | None = None, text: str = "", to: str = "", re: str = "", by: str = "") -> Post:
    """Append one post. Text that looks like a secret is redacted before it is written: the
    channel is read on other screens."""
    problems = []
    lane = ledger.text(lane, 80)
    if not lane:
        problems.append("a post needs the lane it is from (--lane)")
    if kind not in KINDS:
        problems.append(f"kind must be one of: {', '.join(KINDS)}")
    if kind == "status" and state not in STATES:
        problems.append(f"a status needs a state: {', '.join(STATES)}")
    if kind != "status" and state:
        problems.append("only a status post has a state")
    if progress is not None and (isinstance(progress, bool) or not isinstance(progress, int) or not 0 <= progress <= 100):
        problems.append("progress is a whole number from 0 to 100")
    cleaned, _ = redact(ledger.text(text, TEXT_LIMIT))
    if kind != "status" and not cleaned:
        problems.append(f"a {kind} needs text")
    if kind == "flag" and not ledger.text(to, 80):
        problems.append("a flag names the lane it is about (--to)")
    if problems:
        raise ChannelError(problems)
    made = Post(id="", at=at, lane=lane, kind=kind, state=state, task=ledger.text(task, 120), progress=progress,
                text=cleaned, to=ledger.text(to, 80), re=ledger.text(re, 40), by=ledger.text(by, 20))
    digest = hashlib.sha256(json.dumps(made.to_dict(), sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    made = replace(made, id=digest[:8])
    ledger.append(Path(state_dir) / CHANNEL_FILE, made.to_dict())
    return made


def read(state_dir: Path, *, limit: int = READ_LIMIT, lane: str | None = None, kind: str | None = None,
         since: datetime | None = None) -> tuple[list[Post], int]:
    """The newest ``limit`` posts, oldest first, and how many lines could not be read."""
    rows, bad = ledger.read(Path(state_dir) / CHANNEL_FILE)
    posts = []
    for row in rows:
        item = _post_from(row)
        if item is None:
            bad += 1
        elif (lane is None or lane in (item.lane, item.to)) and (kind is None or item.kind == kind) \
                and (since is None or item.at >= since):
            posts.append(item)
    return posts[-limit:] if limit else posts, bad


def _post_from(row: Mapping[str, Any]) -> Post | None:
    try:
        at = from_iso(row["at"])
        progress = row.get("progress")
        if progress is not None and (isinstance(progress, bool) or not isinstance(progress, int)):
            return None
        fields = {key: row.get(key, "") for key in ("id", "lane", "kind", "state", "task", "text", "to", "re", "by")}
        if not all(isinstance(value, str) for value in fields.values()) or not fields["lane"] \
                or fields["kind"] not in KINDS:
            return None
        return Post(at=at, progress=progress, **fields)
    except (KeyError, TypeError, ValueError):
        return None


# -- what the governor recorded ---------------------------------------------------------------------


@dataclass(frozen=True)
class Fact:
    """One task as the governor's decision log has it."""

    task: str
    lane: str
    label: str = ""
    released_at: datetime | None = None
    ended_at: datetime | None = None
    outcome: str = ""  # finished | failed | "" (no outcome recorded)
    failure: str = ""  # the failure class


def governor_facts(rows: Sequence[Mapping[str, Any]]) -> dict[str, Fact]:
    """Tasks run mode released and how they ended, by task id, from decision-log rows."""
    facts: dict[str, Fact] = {}
    for row in rows:
        if row.get("mode") != "run" or isinstance(row.get("task"), bool) or not isinstance(row.get("task"), int):
            continue
        key, lane = str(row["task"]), row.get("lane") if isinstance(row.get("lane"), str) else ""
        try:
            at = from_iso(row["at"])
        except (KeyError, TypeError, ValueError):
            continue
        label = row.get("label") if isinstance(row.get("label"), str) else ""
        known = facts.get(key) or Fact(key, lane, label)
        if row.get("event") == "outcome":
            facts[key] = replace(known, lane=known.lane or lane, label=known.label or label, ended_at=at,
                                 outcome=str(row.get("decision") or ""), failure=str(row.get("class") or ""))
        elif not row.get("event") and row.get("decision") == "release" and row.get("taken"):
            facts[key] = replace(known, lane=lane or known.lane, label=label or known.label, released_at=at,
                                 ended_at=None, outcome="", failure="")
    return facts


def read_governor_log(state_dir: Path, limit: int = 2 * 1024 * 1024) -> list[dict[str, Any]]:
    """The newest part of the decision log (``limit`` bytes)."""
    rows, _ = ledger.read(Path(state_dir) / GOVERNOR_LOG, limit)
    return rows


# -- the board -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LaneRow:
    lane: str
    said: Post | None = None  # the lane's own newest status
    running: tuple[Fact, ...] = ()  # released by the governor, no outcome recorded yet
    last: Fact | None = None  # the newest task the governor saw end on this lane
    checks: tuple[str, ...] = ()  # where what the lane says and what was recorded differ
    flags: tuple[Post, ...] = ()  # open flags other lanes raised about this lane

    @property
    def state(self) -> str:
        if self.said is not None:
            return self.said.state
        return "busy" if self.running else "idle" if self.last else "unknown"

    def to_dict(self) -> dict[str, Any]:
        return {"lane": self.lane, "state": self.state, "said": self.said.to_dict() if self.said else None,
                "running": [_fact_dict(fact) for fact in self.running],
                "last": _fact_dict(self.last) if self.last else None, "checks": list(self.checks),
                "flags": [item.to_dict() for item in self.flags]}


@dataclass(frozen=True)
class Board:
    at: datetime
    lanes: tuple[LaneRow, ...] = ()
    asks: tuple[Post, ...] = ()  # asks nobody answered yet
    recent: tuple[Post, ...] = ()  # newest first
    unreadable: int = 0

    @property
    def checks(self) -> int:
        return sum(len(row.checks) for row in self.lanes)

    def to_dict(self) -> dict[str, Any]:
        return {"at": to_iso(self.at), "lanes": [row.to_dict() for row in self.lanes],
                "asks": [item.to_dict() for item in self.asks], "recent": [item.to_dict() for item in self.recent],
                "unreadable": self.unreadable}


def board(posts: Sequence[Post], facts: Mapping[str, Fact], now: datetime, *, lanes: Sequence[str] = (),
          settings: ChannelSettings | None = None, unreadable: int = 0) -> Board:
    """Each lane's own word next to the governor's record. Pure: the caller reads the files."""
    settings = settings or ChannelSettings()
    stale = timedelta(minutes=settings.stale_minutes)
    names = list(dict.fromkeys([*lanes, *(fact.lane for fact in facts.values() if fact.lane),
                                *(item.lane for item in posts if item.by != OWNER and item.lane != OWNER)]))
    answered = {item.re for item in posts if item.kind == "answer" and item.re}
    rows = []
    for name in names:
        own = [item for item in posts if item.lane == name and item.kind == "status" and item.by != GOVERNOR]
        said = own[-1] if own else None
        mine = sorted((fact for fact in facts.values() if fact.lane == name),
                      key=lambda fact: fact.ended_at or fact.released_at or now)
        running = tuple(fact for fact in mine if fact.released_at and not fact.ended_at)
        ended = [fact for fact in mine if fact.ended_at]
        flags = tuple(item for item in posts if item.kind == "flag" and item.to == name and item.id not in answered)
        rows.append(LaneRow(name, said, running, ended[-1] if ended else None,
                            tuple(_checks(said, running, facts, now, stale)), flags))
    asks = tuple(item for item in posts if item.kind == "ask" and item.id not in answered)
    recent = tuple(reversed(posts[-settings.page_posts:]))
    return Board(now, tuple(rows), asks, recent, unreadable)


def _checks(said: Post | None, running: Sequence[Fact], facts: Mapping[str, Fact], now: datetime,
            stale: timedelta) -> list[str]:
    found = []
    fact = facts.get(said.task) if said is not None and said.task else None
    if said is not None and fact is not None and fact.lane and fact.lane != said.lane:
        fact = None  # a task id of another lane says nothing about this one
    if said is not None and said.state == "done" and fact is not None and fact.outcome == "failed":
        found.append(f"says task {said.task} is done; the governor recorded it as failed"
                     + (f" ({fact.failure})" if fact.failure else ""))
    if said is not None and said.state == "done" and fact is not None and fact.released_at and not fact.ended_at:
        found.append(f"says task {said.task} is done; the queue has not ended it yet")
    if said is not None and said.state == "busy" and fact is not None and fact.ended_at and fact.ended_at > said.at:
        found.append(f"says it is busy on task {said.task}, which ended at {_clock(fact.ended_at)} ({fact.outcome})")
    if said is not None and said.state == "busy" and now - said.at > stale:
        found.append(f"busy, and no word for {_age(now - said.at)}")
    if said is not None and said.state == "idle" and running:
        found.append("says it is idle; the governor released task " + ", ".join(item.task for item in running)
                     + " to it and recorded no end")
    if said is None and running and now - min(item.released_at for item in running) > stale:
        found.append(f"running for {_age(now - min(item.released_at for item in running))} and has not posted")
    return found


# -- text and page ---------------------------------------------------------------------------------


def render_text(found: Board) -> str:
    lines = []
    if not found.lanes:
        lines.append("No lane has posted and the governor has released nothing yet.")
    for row in found.lanes:
        lines.append(f"{row.lane}: {row.state}{_progress_text(row.said)}")
        if row.said is not None:
            about = f"task {row.said.task}: " if row.said.task else ""
            lines.append(f"    said {_age(found.at - row.said.at)} ago: {about}{row.said.text}".rstrip(": ").rstrip())
        for fact in row.running:
            lines.append(f"    governor: task {fact.task}{_label(fact)} released {_age(found.at - fact.released_at)} ago")
        if row.last is not None:
            lines.append(f"    governor: task {row.last.task}{_label(row.last)} {row.last.outcome}"
                         f"{' (' + row.last.failure + ')' if row.last.failure else ''} "
                         f"{_age(found.at - row.last.ended_at)} ago")
        lines.extend(f"    CHECK: {text}" for text in row.checks)
        lines.extend(f"    FLAG from {item.lane} [{item.id}]: {item.text}" for item in row.flags)
    for item in found.asks:
        lines.append(f"open ask [{item.id}] from {item.lane}{' to ' + item.to if item.to else ''}: {item.text}")
    if found.unreadable:
        lines.append(f"({found.unreadable} line(s) of {CHANNEL_FILE} could not be read)")
    return "\n".join(lines)


_CSS = """
:root{color-scheme:light dark;--bg:#ffffff;--panel:#f5f5f3;--text:#191919;--muted:#666666;--line:#dcdcd8;
--busy:#257de0;--ok:#2f8f4e;--warn:#b26a00;--bad:#c0392b}
@media (prefers-color-scheme:dark){:root{--bg:#191919;--panel:#222221;--text:#efefef;--muted:#9c9c9c;
--line:#3a3a38;--busy:#338ced;--ok:#4cb06c;--warn:#e0a030;--bad:#e36a5c}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:16px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,
"Noto Sans","PingFang SC","Microsoft YaHei",sans-serif;-webkit-text-size-adjust:100%}
main{max-width:720px;margin:0 auto;padding:14px}
h1{font-size:1.3rem;margin:0 0 2px}
h2{font-size:1.05rem;margin:24px 0 8px;padding-bottom:4px;border-bottom:1px solid var(--line)}
p{margin:4px 0;overflow-wrap:anywhere}
.muted{color:var(--muted);font-size:.85rem}
.lane{background:var(--panel);border:1px solid var(--line);border-left:5px solid var(--muted);border-radius:6px;
padding:10px 12px;margin:10px 0}
.lane.busy{border-left-color:var(--busy)}.lane.done{border-left-color:var(--ok)}
.lane.blocked{border-left-color:var(--bad)}.lane.waiting{border-left-color:var(--warn)}
.head{display:flex;justify-content:space-between;align-items:baseline;gap:8px}
.head b{font-size:1.05rem}.state{font-size:.85rem;font-weight:600;text-transform:uppercase;letter-spacing:.03em}
.bar{height:8px;background:var(--line);border-radius:4px;overflow:hidden;margin:6px 0}
.bar i{display:block;height:100%;background:var(--busy)}
.check{color:var(--bad);font-weight:600}.flag{color:var(--warn)}
ul{list-style:none;margin:0;padding:0}
li{padding:8px 0;border-bottom:1px solid var(--line);overflow-wrap:anywhere}
li small{color:var(--muted);display:block}
"""


def render_html(found: Board, *, settings: ChannelSettings | None = None, project: str = "",
                extra: Sequence[str] = ()) -> str:
    """The channel as one self-contained page for a phone. Every value is escaped; ``extra`` is
    ready-made HTML sections from other modules (the scores)."""
    settings = settings or ChannelSettings()
    e = html.escape
    out = ["<!doctype html>", '<html lang="en"><head><meta charset="utf-8">',
           '<meta name="viewport" content="width=device-width,initial-scale=1">']
    if settings.refresh_seconds:
        out.append(f'<meta http-equiv="refresh" content="{settings.refresh_seconds}">')
    out += [f"<title>{e(project or 'Trefoil')} crew channel</title>", f"<style>{_CSS.strip()}</style></head><body><main>",
            f"<h1>{e(project or 'Trefoil')} crew channel</h1>",
            f'<p class="muted">As of {e(to_iso(found.at))}. {found.checks} check(s), {len(found.asks)} open ask(s).</p>']
    out.append("<h2>Lanes</h2>")
    if not found.lanes:
        out.append('<p class="muted">No lane has posted and the governor has released nothing yet.</p>')
    for row in found.lanes:
        out.append(f'<section class="lane {e(row.state)}"><div class="head"><b>{e(row.lane)}</b>'
                   f'<span class="state">{e(row.state)}</span></div>')
        if row.said is not None:
            if row.said.progress is not None:
                out.append(f'<div class="bar" title="{row.said.progress}%"><i style="width:{row.said.progress}%"></i></div>')
            about = f"Task {e(row.said.task)}. " if row.said.task else ""
            percent = f" {row.said.progress}%." if row.said.progress is not None else ""
            out.append(f"<p>{about}{e(row.said.text)}{percent}</p>"
                       f'<p class="muted">Said by the lane {e(_age(found.at - row.said.at))} ago.</p>')
        for fact in row.running:
            out.append(f'<p class="muted">Governor: task {e(fact.task)}{e(_label(fact))} released '
                       f"{e(_age(found.at - fact.released_at))} ago, no end recorded.</p>")
        if row.last is not None:
            failure = f" ({e(row.last.failure)})" if row.last.failure else ""
            out.append(f'<p class="muted">Governor: task {e(row.last.task)}{e(_label(row.last))} {e(row.last.outcome)}'
                       f"{failure} {e(_age(found.at - row.last.ended_at))} ago.</p>")
        out.extend(f'<p class="check">Check: {e(text)}</p>' for text in row.checks)
        out.extend(f'<p class="flag">Flag from {e(item.lane)}: {e(item.text)}</p>' for item in row.flags)
        out.append("</section>")
    if found.asks:
        out.append("<h2>Open asks</h2><ul>")
        out.extend(f"<li>{e(item.text)}<small>{e(item.lane)}{' to ' + e(item.to) if item.to else ''}, "
                   f"{e(_age(found.at - item.at))} ago</small></li>" for item in found.asks)
        out.append("</ul>")
    out.extend(extra)
    out.append("<h2>Recent posts</h2>")
    if found.recent:
        out.append("<ul>")
        for item in found.recent:
            who = f"{item.lane} (seen by the governor)" if item.by == GOVERNOR else item.lane
            what = item.kind if item.kind != "status" else item.state
            body = " ".join(part for part in (f"Task {item.task}." if item.task else "", item.text) if part)
            out.append(f"<li>{e(body) or e(what)}<small>{e(who)}, {e(what)}{' to ' + e(item.to) if item.to else ''}, "
                       f"{e(_age(found.at - item.at))} ago</small></li>")
        out.append("</ul>")
    else:
        out.append('<p class="muted">Nothing posted yet.</p>')
    if found.unreadable:
        out.append(f'<p class="muted">{found.unreadable} line(s) of the channel file could not be read.</p>')
    out.append("</main></body></html>")
    return "\n".join(out) + "\n"


def build(config: Config, now: datetime, settings: ChannelSettings | None = None) -> Board:
    settings = settings or load_settings(config)
    posts, bad = read(config.state_dir)
    facts = governor_facts(read_governor_log(config.state_dir))
    return board(posts, facts, now, lanes=sorted(getattr(config, "lanes", {}) or {}), settings=settings, unreadable=bad)


# -- the read-only server --------------------------------------------------------------------------


def is_loopback(host: str) -> bool:
    return host in _LOOPBACK


def make_server(host: str, port: int, page: Callable[[], str], data: Callable[[], str], token: str = "",
                ) -> ThreadingHTTPServer:
    """A server that answers ``GET /`` with the page and ``GET /board.json`` with the board, and
    nothing else: no writes, no files, no other path. A host other than loopback needs a token
    of 16 characters or more, sent as ``?t=``; the page is plain HTTP, so it belongs on a
    network the owner trusts."""
    if not is_loopback(host) and len(token) < 16:
        raise ChannelError("serving beyond this machine needs a token of 16 characters or more")
    expected = token.encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        server_version = "trefoil-channel"
        sys_version = ""

        def do_GET(self) -> None:  # noqa: N802 - the name http.server calls
            self._answer(body=True)

        def do_HEAD(self) -> None:  # noqa: N802
            self._answer(body=False)

        def _answer(self, body: bool) -> None:
            parts = urlsplit(self.path)
            given = (parse_qs(parts.query).get("t") or [""])[0].encode("utf-8")
            if expected and not hmac.compare_digest(given, expected):
                return self._send(403, "text/plain; charset=utf-8", "forbidden\n", body)
            try:
                if parts.path == "/":
                    return self._send(200, "text/html; charset=utf-8", page(), body)
                if parts.path == "/board.json":
                    return self._send(200, "application/json; charset=utf-8", data(), body)
            except Exception as exc:  # noqa: BLE001 - a broken read answers 500, the server stays up
                return self._send(500, "text/plain; charset=utf-8", f"cannot read the channel: {type(exc).__name__}\n", body)
            self._send(404, "text/plain; charset=utf-8", "not found\n", body)

        def _send(self, code: int, kind: str, text: str, body: bool) -> None:
            raw = text.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
            self.end_headers()
            if body:
                self.wfile.write(raw)

        def log_message(self, *args: Any) -> None:  # quiet: the owner's terminal is not an access log
            return

    return ThreadingHTTPServer((host, port), Handler)


# -- helpers ---------------------------------------------------------------------------------------


def _fact_dict(fact: Fact) -> dict[str, Any]:
    return {"task": fact.task, "lane": fact.lane, "label": fact.label,
            "released_at": to_iso(fact.released_at) if fact.released_at else None,
            "ended_at": to_iso(fact.ended_at) if fact.ended_at else None, "outcome": fact.outcome,
            "class": fact.failure}


def _label(fact: Fact) -> str:
    return f" ({fact.label})" if fact.label else ""


def _progress_text(said: Post | None) -> str:
    return f" {said.progress}%" if said is not None and said.progress is not None else ""


def _clock(moment: datetime) -> str:
    return to_iso(moment)


def _age(span: timedelta) -> str:
    seconds = max(0, int(span.total_seconds()))
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 90 * 60:
        return f"{seconds // 60} min"
    if seconds < 48 * 3600:
        return f"{seconds // 3600} h"
    return f"{seconds // 86400} d"
