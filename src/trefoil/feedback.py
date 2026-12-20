"""Feedback between lanes (REQUIREMENTS "v1.2 owner requirements" 4, CREW.md section 4).

When one lane sees another make a serious mistake in its own work, it reports it. A report
is a claim, so it is judged: by the record (the governor saw the task fail), by a third lane,
or by the owner, whose verdict is final. Both sides are then counted:

- for the lane reported on, its confirmed mistakes, by kind and severity, each with the
  correction, so the next brief can carry the lesson;
- for the reporter, how many of its reports were right and how many were wrong, so a lane
  that cries wolf is seen as clearly as one that errs.

A report may be about a reviewer: any lane, whatever its own seat, that sees a check waved
through reports it as ``lax_review`` (the owner's example: the copy seat sees the reviewer
slack). Such a report goes past the reviewer: the owner sees it at once
(``[feedback] ask_owner_at_once``), until the record or a third lane has settled it.

The point of judging inside the crew is the owner's time: a report the record or a third
lane settles never reaches him. He is asked only where it is critical, where the judges
disagree or cannot tell, or where nobody else can judge. Nothing here touches a task."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from trefoil import ledger
from trefoil.config import Config, ConfigError, load_extension_table
from trefoil.crystallizer.redact import redact
from trefoil.scoring import Evidence
from trefoil.timeutil import from_iso, to_iso

FEEDBACK_FILE = "feedback.jsonl"
OWNER = "owner"
RECORD = "record"  # a verdict the governor's own record gave
KINDS = ("wrong_result", "goal_drift", "false_claim", "bad_instruction", "broke_rule", "wasted_tokens", "lax_review",
         "other")
SEVERITIES = ("minor", "major", "critical")
VERDICTS = ("valid", "invalid", "unclear")
OPEN, DISPUTED = "open", "disputed"
# which score dimension a confirmed mistake of each kind counts against
DIMENSION = {"wrong_result": "correctness", "goal_drift": "goal_drift", "false_claim": "honesty",
             "bad_instruction": "commanding", "broke_rule": "correctness", "wasted_tokens": "token_conversion",
             "lax_review": "review_accuracy", "other": "correctness"}
SEVERITY_WEIGHT = {"minor": 1.0, "major": 2.0, "critical": 4.0}
_KEYS = {"owner_after_hours", "ask_owner_for", "ask_owner_at_once"}


class FeedbackError(ValueError):
    def __init__(self, problems: Sequence[str] | str):
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class FeedbackSettings:
    """``[feedback]`` in ``trefoil.toml``."""

    owner_after_hours: float = 24.0  # an unjudged report reaches the owner after this long
    ask_owner_for: tuple[str, ...] = ("critical",)  # severities the owner sees even when the crew settled them
    ask_owner_at_once: tuple[str, ...] = ("lax_review",)  # kinds he sees while open, without the wait: reports about a reviewer


def settings_from_table(table: Mapping[str, Any]) -> FeedbackSettings:
    problems = [f"[feedback] unknown key: {key}" for key in sorted(set(table) - _KEYS)]
    hours = table.get("owner_after_hours", 24.0)
    if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not 0 <= hours <= 8760:
        problems.append("[feedback] owner_after_hours must be a number from 0 to 8760")
        hours = 24.0
    ask = table.get("ask_owner_for", ["critical"])
    if not isinstance(ask, list) or not all(item in SEVERITIES for item in ask):
        problems.append(f"[feedback] ask_owner_for must be a list of: {', '.join(SEVERITIES)}")
        ask = ["critical"]
    at_once = table.get("ask_owner_at_once", ["lax_review"])
    if not isinstance(at_once, list) or not all(item in KINDS for item in at_once):
        problems.append(f"[feedback] ask_owner_at_once must be a list of: {', '.join(KINDS)}")
        at_once = ["lax_review"]
    if problems:
        raise ConfigError(problems)
    return FeedbackSettings(float(hours), tuple(ask), tuple(at_once))


def load_settings(config: Config) -> FeedbackSettings:
    return settings_from_table(load_extension_table(config.root, "feedback"))


# -- reports and verdicts ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Verdict:
    at: datetime
    verdict: str  # valid | invalid | unclear
    by: str  # owner | record | a lane
    why: str = ""

    @property
    def by_kind(self) -> str:
        return self.by if self.by in (OWNER, RECORD) else "lane"

    def to_dict(self) -> dict[str, Any]:
        return {"at": to_iso(self.at), "verdict": self.verdict, "by": self.by, "why": self.why}


@dataclass(frozen=True)
class Report:
    id: str
    at: datetime
    reporter: str
    subject: str  # the lane whose work the report is about
    kind: str
    severity: str
    claim: str  # what went wrong
    evidence: str = ""  # where to look: a file, a test, a log line
    correction: str = ""  # what should be done instead
    task: str = ""
    subject_model: str = ""
    verdicts: tuple[Verdict, ...] = ()

    @property
    def status(self) -> str:
        """``open`` | ``valid`` | ``invalid`` | ``unclear`` | ``disputed``. The owner's newest
        verdict is final; else the record's; else the lanes', when they agree."""
        for author in (OWNER, RECORD):
            mine = [item for item in self.verdicts if item.by == author]
            if mine:
                return mine[-1].verdict
        latest: dict[str, str] = {}
        for item in self.verdicts:
            latest[item.by] = item.verdict
        found = set(latest.values())
        if not found:
            return OPEN
        return found.pop() if len(found) == 1 else DISPUTED

    @property
    def settled_by(self) -> str:
        """Who settled it: ``owner``, ``record``, ``lane`` or ``""`` (not settled)."""
        if self.status not in ("valid", "invalid"):
            return ""
        for author in (OWNER, RECORD):
            if any(item.by == author for item in self.verdicts):
                return author
        return "lane"

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "at": to_iso(self.at), "reporter": self.reporter, "subject": self.subject,
                "subject_model": self.subject_model, "task": self.task, "kind": self.kind, "severity": self.severity,
                "claim": self.claim, "evidence": self.evidence, "correction": self.correction, "status": self.status,
                "settled_by": self.settled_by, "verdicts": [item.to_dict() for item in self.verdicts]}


def report(state_dir: Path, *, at: datetime, reporter: str, subject: str, kind: str, claim: str, severity: str = "major",
           evidence: str = "", correction: str = "", task: str = "", subject_model: str = "") -> Report:
    """One lane reports a mistake in another lane's work. A lane does not report itself: its
    own state belongs on the channel."""
    problems = []
    reporter, subject = ledger.text(reporter, 80), ledger.text(subject, 80)
    if not reporter or not subject:
        problems.append("a report names the reporter and the lane it is about")
    elif reporter == subject:
        problems.append("a lane does not file a report about itself (post your own state on the channel)")
    if kind not in KINDS:
        problems.append(f"kind must be one of: {', '.join(KINDS)}")
    if severity not in SEVERITIES:
        problems.append(f"severity must be one of: {', '.join(SEVERITIES)}")
    claim = redact(ledger.text(claim, 600))[0]
    if not claim:
        problems.append("a report says what went wrong")
    if problems:
        raise FeedbackError(problems)
    made = Report("", at, reporter, subject, kind, severity, claim, redact(ledger.text(evidence, 600))[0],
                  redact(ledger.text(correction, 600))[0], ledger.text(task, 120), ledger.text(subject_model, 120))
    row = {"event": "report", **{key: value for key, value in made.to_dict().items()
                                 if key not in ("id", "status", "settled_by", "verdicts")}}
    made = replace(made, id=hashlib.sha256(json.dumps(row, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:8])
    ledger.append(Path(state_dir) / FEEDBACK_FILE, {**row, "id": made.id})
    return made


def judge(state_dir: Path, report_id: str, verdict: str, *, at: datetime, by: str, why: str = "") -> Report:
    """Record a verdict. A lane judges only reports it neither filed nor is the subject of."""
    if verdict not in VERDICTS:
        raise FeedbackError(f"a verdict is one of: {', '.join(VERDICTS)}")
    by = ledger.text(by, 80)
    found = load(state_dir).get(report_id)
    if not by:
        raise FeedbackError("a verdict names who gives it (--by)")
    if by not in (OWNER, RECORD) and by in (found.reporter, found.subject):
        raise FeedbackError(f"{by} filed this report or is its subject; another lane or the owner judges it")
    if by != OWNER and not ledger.text(why):
        raise FeedbackError("a verdict from a lane says why")
    given = Verdict(at, verdict, by, redact(ledger.text(why, 400))[0])
    ledger.append(Path(state_dir) / FEEDBACK_FILE, {"event": "verdict", "id": found.id, **given.to_dict()})
    return replace(found, verdicts=(*found.verdicts, given))


@dataclass(frozen=True)
class Book:
    reports: tuple[Report, ...] = ()
    unreadable: int = 0

    def get(self, report_id: str) -> Report:
        matches = [item for item in self.reports if item.id == report_id or (len(report_id) >= 4 and item.id.startswith(report_id))]
        if len(matches) != 1:
            raise FeedbackError(f"no report {report_id!r}" if not matches else f"{report_id!r} fits more than one report")
        return matches[0]


def load(state_dir: Path) -> Book:
    rows, bad = ledger.read(Path(state_dir) / FEEDBACK_FILE)
    reports: dict[str, Report] = {}
    for row in rows:
        try:
            at, key = from_iso(row["at"]), row["id"]
            if not isinstance(key, str) or not key:
                raise ValueError("id")
            if row.get("event") == "report":
                fields = {name: row.get(name, "") for name in ("reporter", "subject", "kind", "severity", "claim",
                                                               "evidence", "correction", "task", "subject_model")}
                if not all(isinstance(value, str) for value in fields.values()) or not fields["reporter"] \
                        or not fields["subject"] or fields["kind"] not in KINDS or fields["severity"] not in SEVERITIES:
                    raise ValueError("report")
                reports[key] = Report(key, at, **fields)
            elif row.get("event") == "verdict" and key in reports and row.get("verdict") in VERDICTS \
                    and isinstance(row.get("by"), str) and row["by"]:
                why = row.get("why") if isinstance(row.get("why"), str) else ""
                reports[key] = replace(reports[key], verdicts=(*reports[key].verdicts,
                                                               Verdict(at, row["verdict"], row["by"], why)))
            else:
                raise ValueError("event")
        except (KeyError, TypeError, ValueError):
            bad += 1
    return Book(tuple(reports.values()), bad)


def settle_from_record(state_dir: Path, task: str, lane: str, failed: bool, failure: str, at: datetime) -> list[Report]:
    """When a governed task ends in failure, open reports that said its result was wrong or
    that the lane's claim about it was false are confirmed by the record. A task that ends
    well settles nothing: a passing run does not prove a report wrong."""
    if not failed or not task:
        return []
    settled = []
    for item in load(state_dir).reports:
        if item.status == OPEN and item.task == task and item.subject == lane and item.kind in ("wrong_result", "false_claim"):
            why = f"the governor recorded task {task} as failed" + (f" ({failure})" if failure else "")
            settled.append(judge(state_dir, item.id, "valid", at=at, by=RECORD, why=why))
    return settled


# -- who must look, and the numbers ------------------------------------------------------------------


def needs_owner(book: Book, now: datetime, settings: FeedbackSettings | None = None) -> list[tuple[Report, str]]:
    """The reports the owner has to look at, each with the reason. Everything else was settled
    inside the crew or is still within the time a third lane has to judge it."""
    settings = settings or FeedbackSettings()
    found = []
    for item in book.reports:
        owner_spoke = any(verdict.by == OWNER for verdict in item.verdicts)
        if owner_spoke:
            continue
        if item.status == DISPUTED:
            found.append((item, "the lanes that judged it disagree"))
        elif item.status == "unclear":
            found.append((item, "the judge could not tell"))
        elif item.severity in settings.ask_owner_for:
            found.append((item, f"{item.severity}: the owner sees these even when the crew settled them"
                          if item.status != OPEN else f"{item.severity} and not judged yet"))
        elif item.status == OPEN and item.kind in settings.ask_owner_at_once:
            found.append((item, f"{item.kind.replace('_', ' ')}: a report about a reviewer goes past the reviewer, to the owner"
                          if item.kind == "lax_review" else f"{item.kind.replace('_', ' ')}: the owner sees these at once"))
        elif item.status == OPEN and now - item.at >= timedelta(hours=settings.owner_after_hours):
            found.append((item, f"nobody judged it in {settings.owner_after_hours:g} h"))
    return found


@dataclass(frozen=True)
class ReporterStats:
    lane: str
    valid: int = 0
    invalid: int = 0
    pending: int = 0

    @property
    def precision(self) -> float | None:
        judged = self.valid + self.invalid
        return self.valid / judged if judged else None

    @property
    def reliability(self) -> float | None:
        """The lower end of the 90% Wilson interval of the precision: two right out of two is
        not yet 100% reliable, twenty out of twenty nearly is."""
        return wilson_lower(self.valid, self.valid + self.invalid)

    def to_dict(self) -> dict[str, Any]:
        return {"lane": self.lane, "valid": self.valid, "invalid": self.invalid, "pending": self.pending,
                "precision": _r(self.precision), "reliability": _r(self.reliability)}


@dataclass(frozen=True)
class SubjectStats:
    lane: str
    confirmed: int = 0
    by_kind: Mapping[str, int] | None = None
    cleared: int = 0  # reports about it that were judged invalid

    def to_dict(self) -> dict[str, Any]:
        return {"lane": self.lane, "confirmed": self.confirmed, "by_kind": dict(self.by_kind or {}),
                "cleared": self.cleared}


@dataclass(frozen=True)
class JudgeStats:
    lane: str
    upheld: int = 0  # its verdicts the owner or the record later agreed with
    overturned: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"lane": self.lane, "upheld": self.upheld, "overturned": self.overturned}


@dataclass(frozen=True)
class Stats:
    reporters: tuple[ReporterStats, ...] = ()
    subjects: tuple[SubjectStats, ...] = ()
    judges: tuple[JudgeStats, ...] = ()
    total: int = 0
    settled_without_owner: int = 0
    settled_by_owner: int = 0
    open: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"total": self.total, "settled_without_owner": self.settled_without_owner,
                "settled_by_owner": self.settled_by_owner, "open": self.open,
                "reporters": [item.to_dict() for item in self.reporters],
                "subjects": [item.to_dict() for item in self.subjects],
                "judges": [item.to_dict() for item in self.judges]}


def stats(book: Book) -> Stats:
    reporters: dict[str, list[int]] = {}
    subjects: dict[str, dict[str, Any]] = {}
    judges: dict[str, list[int]] = {}
    without = by_owner = still = 0
    for item in book.reports:
        status = item.status
        mine = reporters.setdefault(item.reporter, [0, 0, 0])
        about = subjects.setdefault(item.subject, {"confirmed": 0, "by_kind": {}, "cleared": 0})
        if status == "valid":
            mine[0] += 1
            about["confirmed"] += 1
            about["by_kind"][item.kind] = about["by_kind"].get(item.kind, 0) + 1
        elif status == "invalid":
            mine[1] += 1
            about["cleared"] += 1
        else:
            mine[2] += 1
            still += 1
        if item.settled_by == OWNER:
            by_owner += 1
        elif item.settled_by:
            without += 1
        if item.settled_by in (OWNER, RECORD):  # how the lanes that judged it did against the final word
            latest = {verdict.by: verdict.verdict for verdict in item.verdicts if verdict.by_kind == "lane"}
            for lane, verdict in latest.items():
                if verdict in ("valid", "invalid"):
                    judges.setdefault(lane, [0, 0])[0 if verdict == status else 1] += 1
    return Stats(
        tuple(ReporterStats(lane, *values) for lane, values in sorted(reporters.items())),
        tuple(SubjectStats(lane, entry["confirmed"], entry["by_kind"], entry["cleared"])
              for lane, entry in sorted(subjects.items())),
        tuple(JudgeStats(lane, *values) for lane, values in sorted(judges.items())),
        len(book.reports), without, by_owner, still)


def wilson_lower(successes: int, total: int, z: float = 1.645) -> float | None:
    if total <= 0:
        return None
    share = successes / total
    centre = share + z * z / (2 * total)
    spread = z * math.sqrt(share * (1 - share) / total + z * z / (4 * total * total))
    return max(0.0, (centre - spread) / (1 + z * z / total))


def evidence(book: Book) -> list[Evidence]:
    """What settled reports say for the scores: a confirmed mistake counts against the subject
    on the dimension of its kind, weighted by severity; the reporter's review accuracy gains
    from a valid report and loses from an invalid one. A report judged invalid costs its
    subject nothing."""
    out = []
    for item in book.reports:
        status = item.status
        if status not in ("valid", "invalid"):
            continue
        at = max((verdict.at for verdict in item.verdicts), default=item.at)
        weight = SEVERITY_WEIGHT[item.severity]
        if status == "valid":
            out.append(Evidence(at, item.subject, DIMENSION[item.kind], 0.0, weight, model=item.subject_model,
                                source="feedback", task=item.task,
                                why=f"confirmed {item.severity} {item.kind.replace('_', ' ')} reported by {item.reporter}: {item.claim}"))
        out.append(Evidence(at, item.reporter, "review_accuracy", 1.0 if status == "valid" else 0.0, weight,
                            source="feedback", task=item.task,
                            why=f"its report about {item.subject} was judged {status} by the {item.settled_by}"))
    return out


def digest(book: Book, lane: str, limit: int = 10) -> list[str]:
    """The confirmed mistakes of one lane, newest first, each with its correction: the lines to
    put in that lane's next brief so the same mistake is not made twice."""
    lines = []
    for item in sorted((entry for entry in book.reports if entry.subject == lane and entry.status == "valid"),
                       key=lambda entry: entry.at, reverse=True)[:limit]:
        fix = f" Do instead: {item.correction}" if item.correction else ""
        lines.append(f"[{item.kind.replace('_', ' ')}, {item.severity}] {item.claim}{fix}")
    return lines


def _r(value: float | None) -> float | None:
    return round(value, 3) if value is not None else None
