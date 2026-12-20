"""Shadow-versus-actual agreement: would shadow mode have done what really happened?

An owner runs ``trefoil gov shadow`` next to their existing scheduler before letting
Trefoil release anything. This module compares the shadow decisions in the decision log
with the start times the external queue reports, so "is it safe to switch to run mode?"
has a measured answer (``trefoil gov agreement``).

Two questions, each answered per item:

1. **Every task that really started.** Did shadow allow it at that time, within one tick?
   If shadow held or skipped it, that is a *shadow too strict* disagreement with shadow's
   reasons. When shadow held it for a hard cap, a hardware limit or a hard limit, reality
   broke that limit: the item is listed first, as "reality was unsafe here".
2. **Every shadow "would release".** Did the task really start within ``window`` minutes?
   If not, that is a *shadow too loose* disagreement with what really happened.

A hold whose only capacity reasons are a full group or a full lane is checked against the
queue's own start and end times: when a task of that group or lane ended after shadow's last
decision and before the real start, and fewer tasks than the cap were running at the start,
the queue only took a slot that had just freed between two ticks. That reason did not hold at
the real start; it is left out of the judgment, and the start is judged on shadow's other
reasons (none left: shadow would have released it at the next tick).

Items that cannot be judged are listed, not counted: a start with no shadow tick around it
(shadow was not running, a missing stretch of the log), a task shadow never decided on before
it started (the queue started it between two ticks), and a release whose window has not
ended yet. Every governor tick writes at least one line to the decision log, so a quiet
stretch with ticks still counts as covered; older logs without those lines show quiet
stretches as gaps, which only makes the report more careful.

A paused group is judged with the owner's ``[governor.groups_paused]`` setting, and the
report says which one: with ``"force-start"`` a paused group is no hold reason, so a
``group G is paused`` reason in older shadow lines is left out of the judgment (the start is
judged on shadow's other reasons), and a start in that group is judged like any other.

The report also lists, apart from the comparison, every task of a governed group that
started while the governor was in run mode without a governor release (``unreleased``): a
task added without ``--stashed`` is started by the queue itself, past every check.

The module only reads. It never touches the queue.
"""

from __future__ import annotations

import re
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Any

from trefoil import groupwatch, unreleased
from trefoil.executors.pueue import ExternalTask
from trefoil.timeutil import from_iso, to_iso

SHADOW = "shadow"
RELEASE = "release"
TOO_STRICT = "shadow too strict"
TOO_LOOSE = "shadow too loose"
DEFAULT_WINDOW_MINUTES = 10.0
DEFAULT_TICK_SECONDS = 30.0  # used when the log holds fewer than two ticks
DEFAULT_THRESHOLD = 95.0
GAP_TICKS = 3.0  # two ticks further apart than this many ticks leave a gap between them

# Reason groups, checked in this order. The first three are limits reality must not break.
# Every pattern is anchored on the start of a reason, in the wording the governor writes: a
# guard's own text, a folder name or an owner's "why" may say anything ("CPU", "quota",
# "folder"), and must not move a reason into another group, least of all an unsafe one.
HARD_LIMIT = "hard limit"
HARD_CAP = "hard cap"
HARDWARE = "hardware limit"
GUARD = "guard"
UNSAFE_GROUPS = (HARD_LIMIT, HARD_CAP, HARDWARE)
GUARD_REFUSAL = "refused by a guard: "
_GROUPS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (HARD_LIMIT, re.compile(r"^hard-limit \[")),
    (HARD_CAP, re.compile(
        r"^(?:lane|account) \S+ max_parallel \d+ reached|^lane \S+ scaled cap \d+ reached|"
        r"^\S+ limit reached \(\d+/\d+ running\)|^effort-cap: ")),
    # a guard's hit: "name [hold]: ...", "name [needs FILE in the task folder]: ...", or the governor's wording for one
    (GUARD, re.compile(r"^[A-Za-z0-9][\w.-]* \[[^\]]+\]: |^needs .+? in the task folder: |^a guard returned the unknown action ")),
    (HARDWARE, re.compile(
        r"^(?:CPU at|average CPU) -?\d+% is over |^RAM at -?\d+% is over |^free (?:RAM|disk) -?\d+ MB is below |"
        r"^GPU \d+ (?:VRAM at -?\d+% is over|VRAM used -?\d+ MB is over|at -?\d+ C is over|drawing -?\d+ W is over)|"
        r"^starting it would (?:leave -?\d+ MB of free (?:RAM|VRAM)|push (?:RAM|VRAM|used VRAM) to )|"
        r"^it needs -?\d+ MB of RAM but ")),
    ("hardware reading missing", re.compile(r"^no hardware reading|^no GPU reading")),
    ("quota", re.compile(
        r"^lane \S+ is out of quota until |^lane \S+ is held until .*: task \d+ ended with quota\b|"
        r"^quota holds could not be read|^account \S+ has \S+ weighted min left|^needs about \d+ min|^backfill job ")),
    ("slot or lock", re.compile(r"^slot |^lock ")),
    ("group paused or full", re.compile(r"^group \S+ (is paused|runs \d+ of)")),
    ("dependency", re.compile(r"^waits for task \d+|^task \d+ did not succeed")),
    ("release order or after", re.compile(
        r"^not in the order file|^the order file cannot be used|^owner held \(|^after: |^waiting for #\d+")),
    ("one release per lane per tick", re.compile(r"^lane \S+ already released task \d+ in this pass")),
    ("task folder", re.compile(r"^task folder .* named in the command does not exist|^its task folder could not be read")),
    ("paused or delayed in the queue", re.compile(
        r"^paused outside the governor|^paused again|^the queue enqueues it by itself")),
)
# what a guard refused, after "refused by a guard: ": a hard limit or an effort cap keeps its group
_REFUSED_AS = (HARD_LIMIT, HARD_CAP)


ORDER = "release order or after"
# a reason in the order's own wording: grouped first, since the owner's why it carries may say anything (D75)
_ORDER_REASON = re.compile(
    r"^(?:owner held \(|waiting for #\d+|waiting: #\d+ failed|after: |not in the order file|the order file cannot be used)")
_PACING = next(pattern for name, pattern in _GROUPS if name == "one release per lane per tick")
# the capacity holds a slot freed between two ticks can clear, with the cap they name
_GROUP_FULL = re.compile(r"^group (?P<name>\S+) runs \d+ of its (?P<cap>\d+) parallel tasks$")
_GROUP_PAUSED = re.compile(r"^group (?P<name>\S+) is paused$")
_LANE_FULL = re.compile(r"^lane (?P<name>\S+) (?:max_parallel|scaled cap) (?P<cap>\d+) reached\b")
_ACCOUNT_FULL = re.compile(r"^account (?P<name>\S+) max_parallel (?P<cap>\d+) reached\b")


@dataclass(frozen=True)
class Item:
    """One comparison: a real start or a shadow release, judged or not."""

    kind: str  # "start" (a task really started) | "release" (shadow would have released it)
    task: int
    lane: str
    at: datetime  # the real start, or when shadow first said release
    agreed: bool | None  # None: could not be judged
    shadow: str = ""  # shadow's side, in words
    reality: str = ""  # what really happened
    group: str = ""  # the reason group a disagreement falls in
    unsafe: bool = False  # reality started it although shadow held it for a hard cap, hardware or hard limit
    why_unjudged: str = ""
    reading: str = ""  # for a disagreement: the hardware reading shadow had in force at that moment

    @property
    def verdict(self) -> str:
        if self.agreed is None:
            return "not judged"
        if self.agreed:
            return "agree"
        return TOO_STRICT if self.kind == "start" else TOO_LOOSE

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "task": self.task, "lane": self.lane, "at": to_iso(self.at), "verdict": self.verdict,
            "shadow": self.shadow, "reality": self.reality, "group": self.group, "unsafe": self.unsafe,
            "why_unjudged": self.why_unjudged, "reading": self.reading,
        }


@dataclass(frozen=True)
class Gap:
    start: datetime
    end: datetime | None  # None: shadow has not ticked since

    def describe(self, now: datetime) -> str:
        end = self.end or now
        minutes = (end - self.start).total_seconds() / 60
        until = to_iso(self.end) if self.end else "now"
        return f"{to_iso(self.start)} to {until} ({minutes:.0f} min without a shadow tick)"


@dataclass(frozen=True)
class AgreementReport:
    since: datetime | None
    now: datetime
    window_minutes: float
    tick_seconds: float
    tick_source: str  # "measured" | "default" | "given"
    threshold: float
    items: tuple[Item, ...] = ()
    gaps: tuple[Gap, ...] = ()
    shadow_ticks: int = 0
    notes: tuple[str, ...] = field(default_factory=tuple)
    started_without_release: tuple[unreleased.Unreleased, ...] = ()  # run-mode time only; not part of the percentage
    groups_paused: Mapping[str, str] = field(default_factory=dict)  # governed group -> the setting it was judged with

    @property
    def judged(self) -> list[Item]:
        return [item for item in self.items if item.agreed is not None]

    @property
    def agreements(self) -> list[Item]:
        return [item for item in self.items if item.agreed]

    @property
    def disagreements(self) -> list[Item]:
        return [item for item in self.items if item.agreed is False]

    @property
    def unsafe(self) -> list[Item]:
        return [item for item in self.disagreements if item.unsafe]

    @property
    def unjudged(self) -> list[Item]:
        return [item for item in self.items if item.agreed is None]

    @property
    def percent(self) -> float | None:
        judged = len(self.judged)
        return 100.0 * len(self.agreements) / judged if judged else None

    @property
    def ready(self) -> bool:
        percent = self.percent
        return percent is not None and percent >= self.threshold and not self.unsafe

    def verdict(self) -> str:
        percent = self.percent
        if percent is None:
            return ("not ready to take over: nothing to compare yet; run `trefoil gov shadow` next to the queue while "
                    "it starts tasks")
        if self.unsafe:
            count = len(self.unsafe)
            return (f"not ready to take over: reality broke a hard cap, a hardware limit or a hard limit "
                    f"{count} time{'s' if count != 1 else ''} (listed first); agreement {percent:.1f}%")
        if percent < self.threshold:
            return f"not ready to take over: agreement {percent:.1f}% is below the {self.threshold:g}% needed"
        return f"ready to take over: agreement {percent:.1f}% (needed {self.threshold:g}%), and reality broke no limit"

    def to_dict(self) -> dict[str, Any]:
        return {
            "since": to_iso(self.since) if self.since else None,
            "now": to_iso(self.now),
            "window_minutes": self.window_minutes,
            "tick_seconds": self.tick_seconds,
            "tick_source": self.tick_source,
            "threshold": self.threshold,
            "shadow_ticks": self.shadow_ticks,
            "judged": len(self.judged),
            "agreements": len(self.agreements),
            "disagreements": len(self.disagreements),
            "unsafe": len(self.unsafe),
            "percent": self.percent,
            "ready": self.ready,
            "verdict": self.verdict(),
            "items": [item.to_dict() for item in self.items],
            "gaps": [{"start": to_iso(gap.start), "end": to_iso(gap.end) if gap.end else None} for gap in self.gaps],
            "notes": list(self.notes),
            "started_without_release": [item.to_dict() for item in self.started_without_release],
            "groups_paused": dict(self.groups_paused),
        }


def reason_group(reasons: Sequence[str]) -> tuple[str, bool]:
    """The group a set of shadow reasons falls in, and whether it is a limit reality must keep.
    A hard limit wins over a hard cap, which wins over hardware, which wins over the rest."""
    found: list[str] = []
    for reason in reasons:
        if _ORDER_REASON.match(reason):
            found.append(ORDER)
            continue
        if reason.startswith(GUARD_REFUSAL):  # a guard's refusal: a guard, unless it refused for a hard limit or cap
            refused = reason[len(GUARD_REFUSAL):]
            found.append(next((name for name, pattern in _GROUPS if name in _REFUSED_AS and pattern.match(refused)), GUARD))
            continue
        for name, pattern in _GROUPS:
            if pattern.match(reason):
                found.append(name)
                break
        else:
            found.append("other")
    for name in UNSAFE_GROUPS:
        if name in found:
            return name, True
    return (found[0] if found else "no reason recorded"), False


def compare(
    records: Iterable[Mapping[str, Any]],
    tasks: Iterable[ExternalTask],
    groups: Mapping[str, str],
    now: datetime,
    *,
    since: datetime | None = None,
    window_minutes: float = DEFAULT_WINDOW_MINUTES,
    tick_seconds: float | None = None,
    threshold: float = DEFAULT_THRESHOLD,
    groups_paused: Mapping[str, str] | None = None,
    accounts: Mapping[str, str] | None = None,
) -> AgreementReport:
    """Compare the shadow records of a decision log with the queue's real start times.

    ``groups`` maps governed queue groups to lanes (``[governor.groups]``); tasks of other
    groups are left out. ``records`` are decision-log rows; rows of other modes are ignored.
    ``groups_paused`` is ``[governor.groups_paused]``: a group set to ``"force-start"`` is
    judged as one where a paused group holds nothing back. ``accounts`` maps a lane to the
    account it shares (``[lanes.X] account``), so a full account can be judged as a handover."""
    paused_modes = {group: groupwatch.mode_of(groups_paused or {}, group) for group in groups}
    records = list(records)
    tasks = list(tasks)
    notes: list[str] = []
    ticks: set[datetime] = set()
    decisions: dict[int, list[tuple[datetime, str, tuple[str, ...], str]]] = {}
    readings: list[tuple[datetime, Mapping[str, Any]]] = []
    unreadable = 0
    for row in records:
        if not isinstance(row, Mapping) or row.get("mode") != SHADOW:
            continue
        try:
            at = from_iso(str(row.get("at")))
        except (TypeError, ValueError):
            unreadable += 1
            continue
        ticks.add(at)
        if row.get("event") == "reading":
            readings.append((at, row))
            continue
        task = row.get("task")
        decision = row.get("decision")
        if row.get("event") or not isinstance(task, int) or isinstance(task, bool) or not isinstance(decision, str):
            continue
        reasons = row.get("reasons") or ()
        reasons = tuple(str(reason) for reason in reasons) if isinstance(reasons, (list, tuple)) else (str(reasons),)
        lane = row.get("lane") if isinstance(row.get("lane"), str) else ""
        decisions.setdefault(task, []).append((at, decision, reasons, lane))
    if unreadable:
        notes.append(f"{unreadable} shadow line{'s' if unreadable != 1 else ''} without a readable time were left out")
    for rows in decisions.values():
        rows.sort(key=lambda item: item[0])

    tick_times = sorted(ticks)
    # the tick of the span judged: a loop that ran with another interval before --since does not set it
    spanned = [at for at in tick_times if (since is None or at >= since) and at <= now]
    tick, source = _tick(spanned if len(spanned) >= 2 else tick_times, tick_seconds)
    tick_delta = timedelta(seconds=tick)
    gaps = _gaps(tick_times, tick_delta, now, since)
    window = timedelta(minutes=window_minutes)
    if not tick_times:
        notes.append("the decision log has no shadow ticks; run `trefoil gov shadow` first")

    governed = [task for task in tasks if task.group in groups]
    by_id = {task.id: task for task in governed}
    items: list[Item] = []

    for task in sorted(governed, key=lambda item: (item.start or now, item.id)):
        if task.start is None or task.start > now or (since is not None and task.start < since):
            continue
        items.append(_judge_start(task, groups[task.group], decisions.get(task.id, []), tick_times, tick_delta,
                                  governed, groups, paused_modes.get(task.group, groupwatch.HOLD), accounts))

    for task_id, rows in sorted(decisions.items()):
        task = by_id.get(task_id)
        # with --since, a run of releases that began before it counts from its first line inside the span
        inside = [row for row in rows if since is None or row[0] >= since]
        for at, lane in _release_episodes(inside):
            items.append(_judge_release(task_id, task, lane or _lane(task, groups), at, window, tick_delta, now))

    readings.sort(key=lambda entry: entry[0])
    items = [_replace(item, reading=_reading_at(readings, item.at)) if item.agreed is False else item for item in items]
    items.sort(key=lambda item: (item.at, item.task, item.kind))
    return AgreementReport(
        since=since, now=now, window_minutes=window_minutes, tick_seconds=tick, tick_source=source,
        threshold=threshold, items=tuple(items), gaps=tuple(gaps), notes=tuple(notes),
        shadow_ticks=sum(1 for at in tick_times if (since is None or at >= since) and at <= now),
        started_without_release=unreleased.started_without_release(records, tasks, groups, since=since),
        groups_paused=paused_modes,
    )


def render(report: AgreementReport) -> str:
    """The report as plain text: counts, unsafe items first, disagreements by reason, the rest, the verdict."""
    lines: list[str] = []
    span = f"since {to_iso(report.since)}" if report.since else "over the whole decision log"
    lines.append(f"Shadow vs actual, {span} (now {to_iso(report.now)})")
    tick_note = {"measured": "measured from the log", "given": "given", "default": "default, too few ticks to measure"}
    lines.append(f"tick {report.tick_seconds:g} s ({tick_note[report.tick_source]}); a shadow release must be followed "
                 f"by a real start within {report.window_minutes:g} min")
    if report.groups_paused:
        settings = ", ".join(f'{group} = "{mode}"' for group, mode in report.groups_paused.items())
        lines.append(f"paused groups judged with [governor.groups_paused]: {settings} (\"force-start\": a paused group "
                     f"holds nothing back, and a start in it is judged like any other)")
    percent = report.percent
    agreement = f"{percent:.1f}%" if percent is not None else "n/a"
    lines.append(f"compared {len(report.judged)}: {len(report.agreements)} agree, {len(report.disagreements)} disagree "
                 f"-> agreement {agreement}; not judged {len(report.unjudged)}; shadow ticks {report.shadow_ticks}")
    if report.unsafe:
        lines.append("")
        lines.append("Reality was unsafe here (shadow held these for a limit, the queue started them anyway):")
        lines.extend(f"  - {_item_line(item)}" for item in report.unsafe)
    others = [item for item in report.disagreements if not item.unsafe]
    if others:
        lines.append("")
        lines.append("Disagreements by reason:")
        by_group: dict[tuple[str, str], list[Item]] = {}
        for item in others:
            by_group.setdefault((item.verdict, item.group), []).append(item)
        for (verdict, group), members in sorted(by_group.items(), key=lambda entry: (-len(entry[1]), entry[0])):
            lines.append(f"  {verdict}, {group} ({len(members)}):")
            lines.extend(f"    - {_item_line(item)}" for item in members)
    if report.started_without_release:
        lines.append("")
        lines.extend(unreleased.render(report.started_without_release))
    if report.unjudged:
        lines.append("")
        lines.append("Not judged:")
        lines.extend(f"  - #{item.task} ({item.kind} at {to_iso(item.at)}): {item.why_unjudged}" for item in report.unjudged)
    if report.gaps:
        lines.append("")
        lines.append("Missing shadow stretches:")
        lines.extend(f"  - {gap.describe(report.now)}" for gap in report.gaps)
    for note in report.notes:
        lines.append(f"note: {note}")
    lines.append("")
    lines.append(f"verdict: {report.verdict()}")
    return "\n".join(lines)


# -- helpers -------------------------------------------------------------------


def _tick(tick_times: Sequence[datetime], given: float | None) -> tuple[float, str]:
    if given is not None and given > 0:
        return float(given), "given"
    diffs = [(later - earlier).total_seconds() for earlier, later in pairwise(tick_times)]
    diffs = [diff for diff in diffs if diff > 0]
    if not diffs:
        return DEFAULT_TICK_SECONDS, "default"
    return max(1.0, float(statistics.median(diffs))), "measured"


def _gaps(tick_times: Sequence[datetime], tick: timedelta, now: datetime, since: datetime | None) -> list[Gap]:
    gaps = [Gap(earlier, later) for earlier, later in pairwise(tick_times) if later - earlier > tick * GAP_TICKS]
    if tick_times and now - tick_times[-1] > tick * GAP_TICKS:
        gaps.append(Gap(tick_times[-1], None))
    if since is not None:
        gaps = [gap for gap in gaps if (gap.end or now) > since]  # a stretch that ends at --since is before it
    return gaps


def _covered(moment: datetime, tick_times: Sequence[datetime], tick: timedelta) -> bool:
    """A shadow tick within one and a half ticks of the moment, on either side."""
    reach = tick * (GAP_TICKS / 2)
    return any(abs(at - moment) <= reach for at in tick_times)


def _judge_start(task: ExternalTask, lane: str, rows: Sequence[tuple[datetime, str, tuple[str, ...], str]],
                 tick_times: Sequence[datetime], tick: timedelta, governed: Sequence[ExternalTask] = (),
                 groups: Mapping[str, str] | None = None, paused_mode: str = groupwatch.HOLD,
                 accounts: Mapping[str, str] | None = None) -> Item:
    start = task.start
    assert start is not None
    base = Item("start", task.id, lane, start, None, reality=f"started at {to_iso(start)}")
    if not _covered(start, tick_times, tick):
        return _replace(base, why_unjudged="no shadow tick around the start (shadow was not running or the log has a gap)")
    before = [row for row in rows if row[0] <= start + tick / 2]
    if not before:
        return _replace(base, why_unjudged="shadow never decided on it before it started (the queue started it "
                                           "between two ticks)")
    # shadow's latest decision before the start is the one in force: a release an earlier tick
    # logged does not cover a hold logged after it (memory ran short in between, say)
    decided_at, decision, reasons, _ = before[-1]
    if decision == RELEASE and decided_at >= start - tick * 1.5:
        return _replace(base, agreed=True, shadow="shadow would have released it")
    shadow = f"shadow said {decision}: " + ("; ".join(reasons) if reasons else "no reason recorded")
    if decision == "hold" and paused_mode == groupwatch.FORCE_START:
        # judged with the setting in force now: a paused group set to "force-start" holds nothing back
        kept = tuple(reason for reason in reasons if not ((match := _GROUP_PAUSED.match(reason))
                                                          and match["name"] == task.group))
        if len(kept) < len(reasons):
            reasons = kept
            shadow += f' (groups_paused.{task.group} = "force-start": its paused group is no hold reason)'
            if not reasons:
                return _replace(base, agreed=True, shadow=shadow + "; shadow would have released it")
    freed: list[str] = []
    if decision == "hold" and reasons:
        # a line stamped after the start (the clocks may differ by the half tick ``before`` allows)
        # was still decided before it: the task was a candidate then, so it had not started
        since = decided_at if decided_at < start else decided_at - tick / 2
        reasons, freed = _freed_between_ticks(task, lane, reasons, since, governed, groups or {}, accounts or {})
    if freed:
        shadow += f" (by the real start a slot had freed: {'; '.join(freed)})"
        if not reasons:
            # held only because its group or lane was full, and a task ended after that tick: the
            # queue took the freed slot first, and shadow would have released it at the next tick
            return _replace(base, agreed=True, shadow=shadow + "; shadow would have released it at the next tick")
    group, unsafe = reason_group(reasons)
    if decision == "hold" and reasons and all(_PACING.search(reason) for reason in reasons):
        # held only because its lane had already released one task in that pass: shadow would
        # have released it at the next tick, which is "within one tick"
        if freed:
            return _replace(base, agreed=True, shadow=shadow + "; shadow would have released it at the next tick")
        return _replace(base, agreed=True, shadow="shadow would have released it at the next tick (one release per "
                                                  "lane per tick)")
    return _replace(base, agreed=False, shadow=shadow, group=group, unsafe=unsafe)


def _freed_between_ticks(task: ExternalTask, lane: str, reasons: tuple[str, ...], decided_at: datetime,
                         governed: Sequence[ExternalTask], groups: Mapping[str, str],
                         accounts: Mapping[str, str] | None = None) -> tuple[tuple[str, ...], list[str]]:
    """Shadow's reasons without the full-group, full-lane and full-account holds that no
    longer held at the real start, and a line for each one left out. ``accounts`` maps a lane
    to its shared account (``[lanes.X] account``).

    Such a hold is left out only with evidence from the queue's own times: a task of that
    group (or lane, or account) ended after shadow's decision and no later than the start,
    and fewer tasks than the cap the reason names were running at the start. A task counts as
    running from its start to its end; a paused task counts too, so the count errs on the side
    of keeping the hold. Without such an end the hold stands, as shadow logged it."""
    start = task.start
    assert start is not None
    accounts = accounts or {}

    def members(name: str, kind: str) -> list[ExternalTask]:
        if kind == "group":
            return [other for other in governed if other.id != task.id and other.group == name]
        if kind == "account":
            return [other for other in governed if other.id != task.id
                    and accounts.get(groups.get(other.group, "")) == name]
        return [other for other in governed if other.id != task.id and groups.get(other.group) == name]

    def running_at(tasks: Sequence[ExternalTask]) -> int:
        return sum(1 for other in tasks if other.start is not None
                   and (other.start < start or (other.start == start and other.id < task.id))
                   and (other.end is None or other.end > start))

    kept: list[str] = []
    freed: list[str] = []
    own = {"group": task.group, "lane": lane, "account": accounts.get(lane)}
    for reason in reasons:
        match, kind = _GROUP_FULL.match(reason), "group"
        if match is None:
            match, kind = _LANE_FULL.match(reason), "lane"
        if match is None:
            match, kind = _ACCOUNT_FULL.match(reason), "account"
        if match is None or match["name"] != own[kind]:
            kept.append(reason)
            continue
        cap = int(match["cap"])
        others = members(match["name"], kind)
        ended = sorted(other.end for other in others if other.end is not None and decided_at < other.end <= start)
        count = running_at(others)
        if not ended or count >= cap:
            kept.append(reason)
            continue
        gap = (start - ended[-1]).total_seconds()
        freed.append(f"{kind} {match['name']} ran {count} of {cap}, a task of it ended {gap:.1f} s before")
    return tuple(kept), freed


def _release_episodes(rows: Sequence[tuple[datetime, str, tuple[str, ...], str]]) -> list[tuple[datetime, str]]:
    """The first moment (and the lane) of every run of consecutive shadow releases of one task."""
    episodes: list[tuple[datetime, str]] = []
    releasing = False
    for at, decision, _, lane in rows:
        if decision == RELEASE and not releasing:
            episodes.append((at, lane))
        releasing = decision == RELEASE
    return episodes


def _judge_release(task_id: int, task: ExternalTask | None, lane: str, at: datetime, window: timedelta,
                   tick: timedelta, now: datetime) -> Item:
    base = Item("release", task_id, lane, at, None, shadow=f"shadow would have released it at {to_iso(at)}")
    start = task.start if task is not None else None
    if start is not None and at - tick * 1.5 <= start <= at + window:
        return _replace(base, agreed=True, reality=f"started at {to_iso(start)}")
    if at + window > now:
        return _replace(base, why_unjudged=f"its {window.total_seconds() / 60:g} min window has not ended yet")
    if task is None:
        return _replace(base, agreed=False, reality="no longer in the queue (removed or cleaned)", group="gone from the queue")
    if start is not None and start > at + window:
        minutes = (start - at).total_seconds() / 60
        return _replace(base, agreed=False, reality=f"started {minutes:.0f} min later, at {to_iso(start)}",
                        group="started later")
    if start is not None:
        return _replace(base, agreed=False, reality=f"had already started at {to_iso(start)}", group="started earlier")
    return _replace(base, agreed=False, reality=f"did not start: still {task.describe()}", group=f"still {task.status}")


def _lane(task: ExternalTask | None, groups: Mapping[str, str]) -> str:
    return groups.get(task.group, "") if task is not None else ""


def _replace(item: Item, **changes: Any) -> Item:
    return replace(item, **changes)


def _item_line(item: Item) -> str:
    lane = f" [{item.lane}]" if item.lane else ""
    reading = f"; reading: {item.reading}" if item.reading else ""
    return f"#{item.task}{lane} at {to_iso(item.at)}: {item.shadow}; reality: {item.reality}{reading}"


def _reading_at(readings: Sequence[tuple[datetime, Mapping[str, Any]]], at: datetime) -> str:
    """The last reading row written at or before ``at``, in words. Reading rows are written only
    when the reading moved by a step, so the last one is the reading shadow had in force."""
    before = [row for when, row in readings if when <= at]
    return describe_reading(before[-1]) if before else ""


def describe_reading(row: Mapping[str, Any]) -> str:
    """A decision-log reading row in words: free RAM, CPU average, VRAM per GPU, probe errors."""
    errors = [str(error) for error in row.get("probe_errors") or ()]
    if row.get("missing"):
        return "no reading (" + "; ".join(errors or ["no hardware reading"]) + ")"
    parts = []
    if isinstance(row.get("ram_free_mb"), (int, float)):
        parts.append(f"free RAM {row['ram_free_mb']:.0f} MB")
    cpu = row.get("cpu_avg_percent", row.get("cpu_percent"))
    if isinstance(cpu, (int, float)):
        parts.append(f"CPU avg {cpu:g}%")
    for gpu in row.get("gpus") or ():
        if isinstance(gpu, Mapping):
            parts.append(f"GPU {gpu.get('index')} VRAM {gpu.get('vram_used_mb')}/{gpu.get('vram_total_mb')} MB")
    parts.extend(f"probe error: {error}" for error in errors)
    return ", ".join(parts) or "an empty reading"
