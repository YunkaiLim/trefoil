"""Commands for the canary analyzer."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from trefoil.adapters import FakeAdapter
from trefoil.adapters.base import RunRequest
from trefoil.canary import stats
from trefoil.canary.analyzer import CanarySettings, History, Line, Sample, score_answer
from trefoil.canary.tasks import TASKS, CanaryTask, get_task
from trefoil.config import load_extension_table
from trefoil.exitcodes import EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE
from trefoil.gitutil import git


def register(commands: Any) -> None:
    canary = commands.add_parser("canary", help="check model quality with simulation-scored tasks")
    actions = canary.add_subparsers(dest="canary_command", required=True, metavar="ACTION")
    listing = actions.add_parser("list", help="list the canary tasks")
    listing.set_defaults(handler=_list)
    show = actions.add_parser("show", help="print a task's prompt")
    show.add_argument("task", metavar="TASK")
    show.set_defaults(handler=_show)
    run = actions.add_parser("run", help="ask a lane for N answers per task, score them and record them")
    run.add_argument("--lane", required=True, help="the lane to ask")
    run.add_argument("--task", action="append", metavar="TASK", help="only this task (may be repeated)")
    run.add_argument("--samples", type=int, metavar="N", help="answers per task (default: [canary] samples)")
    run.add_argument("--model", help="model to request and record (default: lane model)")
    run.set_defaults(handler=_run)
    score = actions.add_parser("score", help="score a file of recorded answers and record them")
    score.add_argument("file", metavar="FILE", help='JSON: {"model": ..., "settings": {...}, "answers": {TASK: [answer, ...]}}')
    score.add_argument("--model", help="model identifier to record instead of the one in the file")
    score.set_defaults(handler=_score)
    report = actions.add_parser("report", help="latest scores with confidence intervals, against each model's history")
    report.add_argument("--model", help="only this model")
    report.add_argument("--json", action="store_true", help="machine-readable output")
    report.set_defaults(handler=_report)
    baseline = actions.add_parser("baseline", help="reset comparisons or freeze the latest runs under a tag")
    baseline.add_argument("--model", required=True)
    choice = baseline.add_mutually_exclusive_group(required=True)
    choice.add_argument("--reset", action="store_true")
    choice.add_argument("--tag")
    baseline.set_defaults(handler=_baseline)
    history = actions.add_parser("history", help="every recorded run")
    history.add_argument("--model", help="only this model")
    history.add_argument("--task", help="only this task")
    history.add_argument("--json", action="store_true", help="machine-readable output")
    history.set_defaults(handler=_history)


def _settings(ctx: Any) -> CanarySettings:
    return CanarySettings.from_table(load_extension_table(ctx.config.root, "canary"))


def _history_store(ctx: Any) -> History:
    return History(ctx.config.db_path, clock=ctx.services.clock)


def _task(ctx: Any, task_id: str) -> CanaryTask | None:
    try:
        return get_task(task_id)
    except KeyError:
        ctx.complain(f"unknown canary task '{task_id}' (tasks: {', '.join(task.id for task in TASKS)})")
        return None


def _list(ctx: Any) -> int:
    for task in TASKS:
        ctx.say(f"{task.id}  {task.title}")
    return EXIT_OK


def _show(ctx: Any) -> int:
    task = _task(ctx, ctx.args.task)
    if task is None:
        return EXIT_USAGE
    ctx.say(task.prompt.rstrip("\n"))
    return EXIT_OK


def _baseline(ctx: Any) -> int:
    history = _history_store(ctx)
    if not ctx.args.reset and (not ctx.args.tag.strip() or not history.report(_settings(ctx), ctx.args.model)):
        ctx.complain("a non-empty tag and a current baseline run are required")
        return EXIT_USAGE
    history.baseline(ctx.args.model, ctx.args.tag or "")
    ctx.say(f"{ctx.args.model} baseline " + ("reset" if ctx.args.reset else f"tagged {ctx.args.tag}"))
    return EXIT_OK


def _run(ctx: Any) -> int:
    settings = _settings(ctx)
    lane = ctx.config.lane(ctx.args.lane)
    adapter = ctx.services.adapters(ctx.config).get(ctx.args.lane)
    if lane is None or adapter is None:
        ctx.complain(f"unknown lane '{ctx.args.lane}' (configured lanes: {', '.join(sorted(ctx.config.lanes))})")
        return EXIT_USAGE
    tasks = [_task(ctx, task_id) for task_id in ctx.args.task] if ctx.args.task else list(TASKS)
    count = settings.samples if ctx.args.samples is None else ctx.args.samples
    if None in tasks or count < 1:
        if count < 1:
            ctx.complain("--samples must be at least 1")
        return EXIT_USAGE
    if not lane.enabled or lane.name in (ctx.queue.holds() if ctx.config.db_path.exists() else {}):
        ctx.complain(f"lane {lane.name} disabled or cooling down")
        return EXIT_PROBLEMS
    calls = count * len(tasks)
    needs_confirmation = lane.requires_approval or (not isinstance(adapter, FakeAdapter) and calls > settings.confirm_over)
    if needs_confirmation and not ctx.confirm(f"Approve {calls} canary calls on {lane.name}?"):
        ctx.complain("approval required")
        return EXIT_PROBLEMS
    if adapter.find() is None:
        ctx.complain(f"the {lane.adapter} CLI for lane '{lane.name}' was not found; nothing was run")
        return EXIT_PROBLEMS
    model = ctx.args.model or lane.model or "unknown"
    history = _history_store(ctx)
    parent = Path(tempfile.gettempdir()).resolve()
    if parent.is_relative_to(ctx.config.root):
        parent = ctx.config.root.parent
    if parent.is_relative_to(ctx.config.root):
        ctx.complain("no scratch location outside the project")
        return EXIT_PROBLEMS
    progress = 0
    stopped = False
    for task in tasks:
        samples: list[Sample] = []
        problem = ""
        for index in range(count):
            progress += 1
            ctx.say(f"[{progress}/{calls}] {task.id} sample {index + 1}/{count}")
            try:
                with tempfile.TemporaryDirectory(prefix="trefoil-canary-", dir=parent) as temp:
                    scratch = Path(temp)
                    if git(scratch, "init", "-q")[0]:
                        ctx.complain("cannot initialize canary scratch repository")
                        return EXIT_PROBLEMS
                    result = adapter.run(RunRequest(
                        canary=True, prompt=task.prompt, cwd=scratch, job_dir=scratch,
                        timeout_s=settings.timeout_seconds, model=ctx.args.model or lane.model,
                    ))
            except OSError as exc:
                ctx.complain(f"canary scratch error: {exc}")
                return EXIT_PROBLEMS
            if not result.ok:
                problem = result.error or ("timed out" if result.timed_out else f"exit code {result.exit_code}")
                break
            samples.append(score_answer(task, result.final_text, settings.seed))
        if problem:
            # A run that could not be made says nothing about the model, so it must not enter the history.
            ctx.complain(f"{task.id}: the agent run failed ({problem}); nothing was recorded for this task")
            stopped = True
            continue
        history.record(task.id, model, "lane", {"lane": lane.name, "adapter": lane.adapter, "samples": count}, settings.seed, samples)
    code = _print_report(ctx, history.report(settings, model=model))
    return EXIT_PROBLEMS if stopped else code


def _score(ctx: Any) -> int:
    settings = _settings(ctx)
    path = Path(ctx.args.file)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        ctx.complain(f"{path}: cannot read recorded answers: {exc}")
        return EXIT_USAGE
    answers = document.get("answers") if isinstance(document, dict) else None
    model = ctx.args.model or (document.get("model") if isinstance(document, dict) else None)
    problems = []
    if not isinstance(answers, dict) or not answers:
        problems.append('"answers" must map task ids to lists of answers')
    else:
        problems += [f"unknown canary task '{task_id}'" for task_id in answers if task_id not in {task.id for task in TASKS}]
        problems += [f'"{task_id}" must be a non-empty list' for task_id, items in answers.items() if not isinstance(items, list) or not items]
    if not isinstance(model, str) or not model:
        problems.append('a model identifier is needed: "model" in the file or --model')
    recorded_settings = document.get("settings", {}) if isinstance(document, dict) else {}
    if not isinstance(recorded_settings, dict):
        problems.append('"settings" must be an object')
    if problems:
        ctx.complain(f"{path}: " + "; ".join(problems))
        return EXIT_USAGE
    history = _history_store(ctx)
    for task in TASKS:
        if task.id not in answers:
            continue
        samples = [score_answer(task, item if isinstance(item, str) else json.dumps(item), settings.seed) for item in answers[task.id]]
        history.record(task.id, model, "recorded", recorded_settings, settings.seed, samples)
    return _print_report(ctx, history.report(settings, model=model))


def _line_dict(line: Line) -> dict[str, Any]:
    def interval(value: stats.Interval) -> dict[str, Any]:
        return {"n": value.n, "mean": round(value.mean, 6), "low": round(value.low, 6), "high": round(value.high, 6)}

    return {
        "model": line.model,
        "task": line.task,
        "run": line.run_id,
        "current": interval(line.current),
        "invalid_answers": line.invalid,
        "history": {**interval(line.baseline), "runs": line.baseline_runs},
        "verdict": line.verdict,
    }


def _print_report(ctx: Any, lines: list[Line], as_json: bool = False) -> int:
    regressed = any(line.verdict == stats.REGRESSION for line in lines)
    if as_json:
        ctx.say(json.dumps([_line_dict(line) for line in lines], indent=2))
        return EXIT_PROBLEMS if regressed else EXIT_OK
    if not lines:
        ctx.say("No canary runs recorded yet.")
        return EXIT_OK
    settings = _settings(ctx)
    ctx.say(f"Mean score [{settings.confidence:.0%} confidence interval], latest run against the model's earlier runs:")
    model = None
    for line in lines:
        if line.model != model:
            model = line.model
            ctx.say(f"{model}")
        invalid = f", {line.invalid} invalid" if line.invalid else ""
        past = "history none"
        if line.baseline.n:
            pool = line.baseline
            past = f"history {pool.mean:.3f} [{pool.low:.3f}, {pool.high:.3f}] (n={pool.n}, {line.baseline_runs} run(s))"
        ctx.say(f"  {line.task}  {line.current.describe()}{invalid}  {past}  {line.verdict}")
    if regressed:
        ctx.say("Regression requires a gap of at least 0.03 after the interval floor and three-task correction.")
    return EXIT_PROBLEMS if regressed else EXIT_OK


def _report(ctx: Any) -> int:
    return _print_report(ctx, _history_store(ctx).report(_settings(ctx), model=ctx.args.model), as_json=ctx.args.json)


def _history(ctx: Any) -> int:
    settings = _settings(ctx)
    runs = _history_store(ctx).runs(model=ctx.args.model, task=ctx.args.task)
    if ctx.args.json:
        ctx.say(
            json.dumps(
                [
                    {
                        "run": run.id,
                        "recorded_at": run.recorded_at,
                        "model": run.model,
                        "task": run.task,
                        "source": run.source,
                        "settings": run.settings,
                        "seed": run.seed,
                        "scores": list(run.scores),
                        "invalid_answers": run.invalid,
                    }
                    for run in runs
                ],
                indent=2,
            )
        )
        return EXIT_OK
    if not runs:
        ctx.say("No canary runs recorded yet.")
        return EXIT_OK
    for run in runs:
        invalid = f", {run.invalid} invalid" if run.invalid else ""
        ctx.say(f"#{run.id}  {run.recorded_at}  {run.model}  {run.task}  {run.source}  {run.interval(settings.confidence).describe()}{invalid}")
    return EXIT_OK
