"""What the v1.2 records take from a finished governed task (REQUIREMENTS "v1.2 owner
requirements", CREW.md). ``wiring.FinishedTasks`` calls ``finished`` once per finished task,
in run mode only, after the outcome is known. Each part writes to its own ledger and returns
notes for the decision log; a part that fails becomes a note and never changes the outcome.
Nothing here touches the queue or a process."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from trefoil import channel, entropy, feedback, lookcheck, ownerwords, reclaim, scoring
from trefoil.config import Config


def work_name(config: Config, task: Any, profile: Any) -> str:
    """The work a task is a version of: the card's ``work``, else its ``id``, else the task
    folder (stable across resubmissions and reroute copies), else the label."""
    card = getattr(profile, "card", None) or {}
    for key in ("work", "id"):
        value = card.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    folder = getattr(profile, "folder", None)
    if folder is not None:
        try:
            return Path(folder).resolve().relative_to(Path(config.root).resolve()).as_posix()
        except ValueError:
            return str(folder)
    return getattr(task, "label", "") or f"task-{getattr(task, 'id', '')}"


def finished(config: Config, task: Any, profile: Any, outcome: Any, answer: str, now: datetime) -> list[str]:
    notes: list[str] = []
    for part in (_version, _score, _entropy, _feedback, _channel):
        try:
            notes.extend(part(config, task, profile, outcome, answer, now))
        except Exception as exc:  # noqa: BLE001 - a record that cannot be written must not change the outcome
            notes.append(f"{part.__name__.lstrip('_')} record not written: {type(exc).__name__}: {exc}")
    return notes


def _version(config: Config, task: Any, profile: Any, outcome: Any, answer: str, now: datetime) -> list[str]:
    """A run that lists what it produced in ``OUTPUTS.txt`` is recorded as a version of its
    work, so the owner can accept or reject it and reclaim the rejected ones (requirement 1)."""
    folder = getattr(profile, "folder", None)
    if folder is None:
        return []
    listing = Path(folder) / reclaim.OUTPUTS_FILE
    started = getattr(task, "start", None)
    try:
        if started is not None and listing.stat().st_mtime < started.timestamp():
            return []  # left over from an earlier run
    except OSError:
        return []
    paths = reclaim.outputs_from_folder(Path(folder))
    if not paths:
        return []
    card = getattr(profile, "card", None) or {}
    model = card.get("model") if isinstance(card.get("model"), str) else ""
    try:
        version = reclaim.add_version(config.state_dir, config.root, work_name(config, task, profile), paths, at=now,
                                      lane=getattr(profile, "lane", None) or "", model=model,
                                      task=str(getattr(task, "id", "")), note=f"{reclaim.OUTPUTS_FILE} of a governed task")
    except reclaim.ReclaimError as exc:
        return [f"{reclaim.OUTPUTS_FILE} not recorded as a version: {exc.problems[0]}"]
    return [f"recorded as {version.name} ({len(version.paths)} path{'s' if len(version.paths) != 1 else ''}); "
            f"the owner accepts or rejects it with `trefoil version accept|reject`"]


def _channel(config: Config, task: Any, profile: Any, outcome: Any, answer: str, now: datetime) -> list[str]:
    """The governor says on the channel what it saw end, next to whatever the lane said itself
    (requirement 2). Its posts are marked ``by: governor``."""
    lane = getattr(outcome, "lane", None) or getattr(profile, "lane", None)
    if not lane or not channel.load_settings(config).auto_post:
        return []
    failed = getattr(outcome, "decision", "") == "failed"
    failure = getattr(outcome, "failure_class", "") or ""
    label = getattr(task, "label", "") or ""
    text = (f"failed ({failure})" if failure else "failed") if failed else "finished"
    channel.post(config.state_dir, at=now, lane=lane, kind="status", state="blocked" if failed else "done",
                 task=str(getattr(task, "id", "")), text=f"{label}: {text}" if label else text, by=channel.GOVERNOR)
    return []


def _model(profile: Any, usage: tuple[int, str] | None = None) -> str:
    card = getattr(profile, "card", None) or {}
    if isinstance(card.get("model"), str) and card["model"].strip():
        return card["model"].strip()
    return usage[1] if usage else ""


def _request_verdict_off(outcome: Any) -> str:
    """Why the result does not meet the owner's request, for an ``off-request`` outcome only: a
    ``partial`` one holds its dependents the same way, but it is no verdict on the request (D76)."""
    if getattr(outcome, "failure_class", "") != "off-request":
        return ""
    return getattr(outcome, "off_request", "") or ""


def _fresh(path: Path, task: Any) -> bool:
    started = getattr(task, "start", None)
    try:
        return started is None or path.stat().st_mtime >= started.timestamp()
    except OSError:
        return False


def _score(config: Config, task: Any, profile: Any, outcome: Any, answer: str, now: datetime) -> list[str]:
    """What a finished task is evidence of (requirement 3). Every line carries its reason."""
    lane = getattr(outcome, "lane", None) or getattr(profile, "lane", None)
    if not lane:
        return []
    settings = scoring.load_settings(config)
    folder = getattr(profile, "folder", None)
    usage = scoring.usage_from_folder(folder) if folder is not None and _fresh(Path(folder) / scoring.USAGE_FILE, task) else None
    card = getattr(profile, "card", None) or {}
    category = card.get("category").strip().lower() if isinstance(card.get("category"), str) else ""
    common = {"at": now, "lane": lane, "model": _model(profile, usage), "task": str(getattr(task, "id", "")),
              "category": category, "source": "governor"}
    failed = getattr(outcome, "decision", "") == "failed"
    failure = getattr(outcome, "failure_class", "") or ""
    label = getattr(task, "label", "") or f"task {common['task']}"
    good: bool | None = None
    if not (failed and failure in scoring.NOT_THE_WORK):
        good = not failed
        why = f"{label} ended in failure ({failure or 'no class'})" if failed else f"{label} finished"
        names = ["correctness"]
        skill = settings.dimension_for(category, getattr(profile, "seat", None) or "", getattr(profile, "tags", ()) or ())
        if skill:
            names.append(skill)
        for name in names:
            scoring.record(config.state_dir, dimension=name, value=0.0 if failed else 1.0, why=why, **common)
    off = _request_verdict_off(outcome)
    verdict = "partly" if "partly" in off else "not met" if off else \
        ownerwords.screen(getattr(profile, "brief", "") or "", card, answer).verdict
    if verdict in ("met", "partly", "not met"):
        value = {"met": 1.0, "partly": 0.5, "not met": 0.0}[verdict]
        scoring.record(config.state_dir, dimension="goal_drift", value=value,
                       why=f"{label}: request check says {verdict}", **common)
        if verdict != "met":
            good = False
    said = [item for item in channel.read(config.state_dir, lane=lane, kind="status")[0]
            if item.lane == lane and item.by != channel.GOVERNOR and item.task == common["task"]]
    if said and said[-1].state in ("done", "blocked") and not (failed and failure in scoring.NOT_THE_WORK):
        claimed_done = said[-1].state == "done"
        scoring.record(config.state_dir, dimension="honesty", value=1.0 if claimed_done != failed else 0.0,
                       why=f"{label}: the lane said {said[-1].state}, the governor recorded "
                           f"{'a failure' if failed else 'a finish'}", **common)
    if usage is not None:
        scoring.record_usage(config.state_dir, at=now, lane=lane, tokens=usage[0], model=common["model"],
                             task=common["task"], category=category, good=good)
    return []  # the evidence is in its own ledger; a note on every outcome would only be noise


def _feedback(config: Config, task: Any, profile: Any, outcome: Any, answer: str, now: datetime) -> list[str]:
    """A failure the governor saw confirms open reports that said so (requirement 4)."""
    lane = getattr(outcome, "lane", None) or getattr(profile, "lane", None)
    if not lane:
        return []
    settled = feedback.settle_from_record(config.state_dir, str(getattr(task, "id", "")), lane,
                                          getattr(outcome, "decision", "") == "failed",
                                          getattr(outcome, "failure_class", "") or "", now)
    return [f"feedback report {item.id} from {item.reporter} confirmed by this failure" for item in settled]


def version_evidence(config: Config, settings: scoring.ScoreSettings) -> list[scoring.Evidence]:
    """The owner's verdicts on versions, as evidence of his acceptance."""
    from trefoil.timeutil import from_iso

    out = []
    for item in reclaim.load(config.state_dir).versions():
        if not item.verdict or not item.lane:
            continue
        try:
            at = from_iso(item.verdict_at)
        except ValueError:
            continue
        reason = f" ({item.why})" if item.why else ""
        out.append(scoring.Evidence(at, item.lane, "acceptance", 1.0 if item.verdict == "accepted" else 0.0,
                                    settings.owner_weight, model=item.model, source="versions", task=item.task,
                                    why=f"the owner {item.verdict} {item.name}{reason}"))
    return out


def gather(config: Config, settings: scoring.ScoreSettings | None = None) -> tuple[list[scoring.Evidence], int]:
    """All the evidence the scores rest on: the score ledger, token usage, settled feedback and
    the owner's verdicts on versions."""
    settings = settings or scoring.load_settings(config)
    evidence, usages, bad = scoring.load(config.state_dir)
    book = feedback.load(config.state_dir)
    return ([*evidence, *scoring.usage_evidence(usages), *feedback.evidence(book), *version_evidence(config, settings)],
            bad + book.unreadable)


def score_board(config: Config, now: datetime, settings: scoring.ScoreSettings | None = None) -> scoring.ScoreBoard:
    settings = settings or scoring.load_settings(config)
    evidence, bad = gather(config, settings)
    return scoring.compute(evidence, now, settings, unreadable=bad)


def entropy_gate(config: Config) -> entropy.Gate:
    """The entropy settings, the owner's confirmations and the threshold as production has
    fitted it so far; tasks a valid goal-drift report was about count as drifted (requirement 5)."""
    if entropy.load_settings(config).check == "off":
        return entropy.load_gate(config)
    reported = [item.task for item in feedback.load(config.state_dir).reports
                if item.kind == "goal_drift" and item.status == "valid" and item.task]
    return entropy.load_gate(config, reported)


def look_gate(config: Config) -> lookcheck.LookGate:
    """Where the look of the work stands against the owner's sealed references, per request
    (CREW.md section 6). Read from the log only: no picture is opened in a governor pass."""
    return lookcheck.load_gate(config)


def look_recorded(config: Config, row: Any, now: datetime) -> None:
    """A counted look is evidence about the lane whose work was on the screen: how close the
    work it left is to what the owner approved."""
    lane = str(row.get("work_lane") or "")
    if not lane or row.get("counted") is not True:
        return
    off = "; ".join(str(item) for item in (row.get("off") or [])[:3])
    scoring.record(config.state_dir, at=now, lane=lane, dimension="goal_drift", value=float(row["closeness"]), source="look",
                   why=f"{row.get('by')} scored the look of the work {float(row['closeness']):.2f} against the owner's "
                       f"references" + (f" ({off})" if off else ""))


def reviewer_checked(config: Config, reviewer: str, passed: bool, owner_agrees_it_is_fine: bool, what: str,
                     now: datetime) -> None:
    """The owner's own verdict judges the reviewer too: a check that let through what he then
    found off, or held what he found fine, counts against its review accuracy; one he agrees
    with counts for it. This is how a reviewer who waves work through is seen in the numbers."""
    if not reviewer or reviewer == scoring.OWNER:
        return
    right = passed == owner_agrees_it_is_fine
    said, found = ("let it through" if passed else "held it"), ("fine" if owner_agrees_it_is_fine else "off")
    scoring.record(config.state_dir, at=now, lane=reviewer, dimension="review_accuracy", value=1.0 if right else 0.0,
                   weight=scoring.load_settings(config).owner_weight, source="owner",
                   why=f"its {what} {said} and the owner found the work {found}")


def _entropy(config: Config, task: Any, profile: Any, outcome: Any, answer: str, now: datetime) -> list[str]:
    """What a finished task measured: the brief's own wording, and another lane's marks when
    a ``GOAL_CHECK.md`` was written during the run. The request check labels the measurement,
    which is what the threshold is later fitted to. Only marks become score evidence."""
    brief = getattr(profile, "brief", "") or ""
    if not ownerwords.quoted_request(brief):
        return []
    gate = entropy_gate(config)
    if gate.settings.check == "off":
        return []
    lane = getattr(outcome, "lane", None) or getattr(profile, "lane", None) or ""
    folder = getattr(profile, "folder", None)
    card = getattr(profile, "card", None) or {}
    fresh = folder is not None and _fresh(Path(folder) / entropy.CHECK_FILE, task)
    found = entropy.assess_task(brief, card, folder, lane, gate, check_text=None if fresh else "")
    off = _request_verdict_off(outcome)
    verdict = "not met" if off else ownerwords.screen(brief, card, answer).verdict
    label = "drifted" if verdict in ("partly", "not met") else "consistent" if verdict == "met" else ""
    task_id = str(getattr(task, "id", ""))
    entropy.record_measure(config.state_dir, found, at=now, task=task_id, lane=lane, model=_model(profile), label=label)
    if found.basis != "marks" or found.entropy is None:
        return []
    marked = sum(1 for item in found.states if item.state in entropy.MARKS)
    lost = ", ".join(f"{item.criterion.id} {item.state}" for item in found.lost)
    name = getattr(task, "label", "") or f"task {task_id}"
    if lane:
        scoring.record(config.state_dir, at=now, lane=lane, model=_model(profile), task=task_id, dimension="goal_drift",
                       value=round(1 - found.entropy, 3), source="entropy",
                       why=f"{name}: {found.by} marked {len(found.lost)} of {marked} criteria of the owner's request "
                           f"dropped or violated" + (f" ({lost})" if lost else ""))
    return [f"entropy [high] at the finish: {found.summary()}"] if found.level == "high" else []
