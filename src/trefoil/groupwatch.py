"""What a governed queue group's own state means for the governor (issues 44 and 47).

Two group settings of the queue can start work behind the governor's back:

* **A paused group** (``pueue pause --group G``). By default, ``[governor.groups_paused] G = "hold"``,
  nothing new is released in it. Some owners keep a group paused on purpose and force-start single
  tasks in it with ``pueue start <id>``, which pueue allows: ``pueue start --group G`` would wake every
  paused task of the group at once. With ``G = "force-start"`` the governor releases the same way,
  task by task, and never resumes the group.
* **Queued tasks behind a parallel above the lane cap** (the restart hazard). The queue's own
  scheduler starts up to ``parallel`` of them at once after a daemon restart or a group resume,
  whatever the governor decided.

Everything here only reads the queue's status. Nothing is started, stashed or paused.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from trefoil.config import Config
from trefoil.executors.pueue import PAUSED, QUEUED, ExternalTask, GroupState

HOLD = "hold"
FORCE_START = "force-start"
MODES = (HOLD, FORCE_START)
GROUP_PAUSED = "Paused"  # pueue's status of a paused group
EVENT = "restart_hazard"  # decision-log row: a hazard began, changed or ended
RECENT_STARTS = timedelta(hours=1)  # doctor: starts in a paused group this recent are named


def mode_of(groups_paused: Mapping[str, str], group: str) -> str:
    """The owner's setting for a paused ``group``; ``"hold"`` when none is set."""
    return groups_paused.get(group, HOLD)


def is_paused(state: GroupState | None) -> bool:
    return state is not None and state.status == GROUP_PAUSED


def force_starts(groups_paused: Mapping[str, str], group: str, state: GroupState | None) -> bool:
    """True when ``group`` is paused and its tasks are to be force-started one by one."""
    return is_paused(state) and mode_of(groups_paused, group) == FORCE_START


# -- paused groups -------------------------------------------------------------------------


@dataclass(frozen=True)
class PausedGroup:
    """A governed group the queue has paused, with the owner's setting for it."""

    group: str
    lane: str
    mode: str  # hold | force-start
    paused_tasks: tuple[int, ...] = ()  # its own paused tasks: a group resume would wake all of them

    def describe(self) -> str:
        if self.mode == FORCE_START:
            text = (f'group {self.group} (lane {self.lane}) is paused; groups_paused.{self.group} = "force-start": '
                    f"releases go task by task with `pueue start <id>`, and the group is never resumed")
        else:
            text = (f'group {self.group} (lane {self.lane}) is paused; groups_paused.{self.group} = "hold" (the '
                    f'default): nothing new is released in it until it is resumed ("force-start" releases task '
                    f"by task instead)")
        if self.paused_tasks:
            count = len(self.paused_tasks)
            text += (f"; {count} paused task{'s' if count != 1 else ''} in it ({', '.join(map(str, self.paused_tasks))}) "
                     f"would all resume on `pueue start --group {self.group}`")
        return text

    def to_dict(self) -> dict[str, Any]:
        return {"group": self.group, "lane": self.lane, "mode": self.mode, "paused_tasks": list(self.paused_tasks),
                "message": self.describe()}


def paused_groups(tasks: Iterable[ExternalTask], states: Mapping[str, GroupState], governed: Mapping[str, str],
                  groups_paused: Mapping[str, str]) -> tuple[PausedGroup, ...]:
    """Every governed group the queue has paused, in config order."""
    tasks = list(tasks)
    found = []
    for group, lane in governed.items():
        if not is_paused(states.get(group)):
            continue
        paused = tuple(sorted(task.id for task in tasks if task.group == group and task.status == PAUSED))
        found.append(PausedGroup(group, lane, mode_of(groups_paused, group), paused))
    return tuple(found)


def started_in_paused(tasks: Iterable[ExternalTask], states: Mapping[str, GroupState], governed: Mapping[str, str],
                      groups_paused: Mapping[str, str], now: datetime) -> tuple[str, ...]:
    """For ``trefoil doctor``: one note per governed group that is paused, is set to ``"hold"``,
    and has tasks that started within the last hour. Something force-starts tasks there, which
    the governor, holding the whole group, would never do."""
    tasks = list(tasks)
    notes = []
    for group in governed:
        if not is_paused(states.get(group)) or mode_of(groups_paused, group) != HOLD:
            continue
        if any(task.group == group and task.start is not None and now - RECENT_STARTS <= task.start <= now
               for task in tasks):
            notes.append(f"group {group} is paused but tasks start in it (force-start by another tool?): "
                         f'set groups_paused.{group} = "force-start" if that is intended')
    return tuple(notes)


# -- the restart hazard ----------------------------------------------------------------------


@dataclass(frozen=True)
class Hazard:
    """Queued tasks of a governed group whose parallel lets the queue start more than the lane cap."""

    group: str
    lane: str
    queued: tuple[int, ...]  # the queued task ids
    parallel: int  # the group's parallel setting; 0 = unlimited
    cap: int  # the lane's max_parallel

    @property
    def key(self) -> tuple[str, int, int]:
        """What makes it a new hazard: the group, its parallel and the cap (a count that drops as
        tasks start is the same hazard)."""
        return self.group, self.parallel, self.cap

    @property
    def at_once(self) -> int:
        return len(self.queued) if not self.parallel else min(self.parallel, len(self.queued))

    def describe(self) -> str:
        shown = str(self.parallel) if self.parallel else "unlimited"
        return (f"restart hazard: group {self.group} has {len(self.queued)} queued tasks and parallel {shown} > lane "
                f"cap {self.cap}; a daemon restart or a group resume starts up to {self.at_once} at once")

    def fix(self) -> str:
        ids = " ".join(map(str, self.queued))
        return (f"stash them (`pueue stash {ids}`) or set the group's parallel to the cap "
                f"(`pueue parallel --group {self.group} {self.cap}`)")

    def to_dict(self) -> dict[str, Any]:
        return {"group": self.group, "lane": self.lane, "queued": list(self.queued), "parallel": self.parallel,
                "cap": self.cap, "message": self.describe(), "fix": self.fix()}


def restart_hazards(tasks: Iterable[ExternalTask], states: Mapping[str, GroupState], governed: Mapping[str, str],
                    config: Config, *, queued: Iterable[int] | None = None) -> tuple[Hazard, ...]:
    """Governed groups with more queued tasks than their lane's ``max_parallel`` and a parallel
    above that cap (or unlimited). ``queued`` overrides which tasks count as queued (the governor
    passes the state after its own stash and enqueue calls of the tick). A lane without a cap, or
    a group whose parallel the queue did not report, is not judged."""
    tasks = list(tasks)
    wanted = set(queued) if queued is not None else {task.id for task in tasks if task.status == QUEUED}
    found = []
    for group, lane_name in governed.items():
        state = states.get(group)
        lane = config.lane(lane_name)
        cap = lane.max_parallel if lane is not None else None
        if state is None or state.parallel is None or not cap:
            continue
        if state.parallel and state.parallel <= cap:
            continue
        ids = tuple(sorted(task.id for task in tasks if task.group == group and task.id in wanted))
        if len(ids) > cap:
            found.append(Hazard(group, lane_name, ids, state.parallel, cap))
    return tuple(found)


def newest_rows(rows: Iterable[Mapping[str, Any]], mode: str | None = None) -> dict[str, Mapping[str, Any]]:
    """The newest ``restart_hazard`` row per group (of ``mode``, when given)."""
    newest: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        if not isinstance(row, Mapping) or row.get("event") != EVENT or not isinstance(row.get("group"), str):
            continue
        if mode is not None and row.get("mode") != mode:
            continue
        newest[row["group"]] = row
    return newest


def row_key(row: Mapping[str, Any]) -> tuple[str, int, int] | None:
    """The hazard a log row stands for, or None when it records that the hazard ended."""
    if row.get("cleared"):
        return None
    parallel, cap = row.get("parallel"), row.get("cap")
    if not isinstance(parallel, int) or not isinstance(cap, int):
        return None
    return str(row.get("group")), parallel, cap


def report_section(tasks: Iterable[ExternalTask], states: Mapping[str, GroupState] | None, governed: Mapping[str, str],
                   groups_paused: Mapping[str, str], config: Config) -> tuple[list[str], dict[str, Any]]:
    """The owner report's "Queue groups" section (empty when there is nothing to say) and its
    JSON: the paused governed groups with the owner's setting, and the restart hazards now.
    ``states`` None: the queue was not read, so nothing is said about its groups."""
    if states is None:
        return [], {"read": False, "paused": [], "restart_hazards": []}
    tasks = list(tasks)
    paused = paused_groups(tasks, states, governed, groups_paused)
    hazards = restart_hazards(tasks, states, governed, config)
    lines: list[str] = []
    if paused or hazards:
        lines += ["## Queue groups", ""]
        lines += [f"- {item.describe()}" for item in paused]
        lines += [f"- {hazard.describe()}; fix: {hazard.fix()}" for hazard in hazards]
    return lines, {"read": True, "paused": [item.to_dict() for item in paused],
                   "restart_hazards": [hazard.to_dict() for hazard in hazards]}
