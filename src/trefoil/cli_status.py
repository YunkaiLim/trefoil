"""``trefoil gov status --html FILE``: reads the decision log, the queue (``pueue status
--json`` only), the hardware history and the report state, and writes the page that
``trefoil.statuspage`` renders. It sends nothing to the queue."""

from __future__ import annotations

import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from trefoil import planner, report, statuspage
from trefoil.effort import lane_cap, load_rules
from trefoil.exitcodes import EXIT_OK, EXIT_USAGE
from trefoil.governor import LOG_FILE, load_governor_settings, make_client
from trefoil.hardware.history import history_path, load_samples
from trefoil.power import FullPower
from trefoil.wiring import compose_report, read_decision_log

DEFAULT_HOURS = 6.0
MAX_HOURS = 48.0  # the history keeps about this much


def write_status_page(ctx: Any, last_report: datetime | None) -> int:
    hours = ctx.args.hours
    if not 0 < hours <= MAX_HOURS:
        ctx.complain(f"trefoil: --hours must be above 0 and at most {MAX_HOURS:g}")
        return EXIT_USAGE
    config = ctx.config
    now = ctx.services.clock()
    settings = load_governor_settings(config)
    rules = load_rules(config.root)
    notes: list[str] = []
    tasks, groups = [], {}
    if settings.groups:
        try:
            tasks, groups = make_client(config, settings, ctx.services.pueue_run or subprocess.run).read()
        except Exception as exc:  # the decision log still says a lot
            notes.append(f"the queue could not be read, so the counts come from the decision log only: {exc}")
    else:
        notes.append("no governed groups in [governor.groups]")
    holds = dict(ctx.queue.holds()) if config.db_path.exists() else {}
    rows = read_decision_log(config.state_dir / LOG_FILE)
    power = FullPower(config.state_dir, rules, ctx.services.clock)
    built = compose_report(
        config, rows, tasks, now, settings=settings, report_settings=report.load_settings(config.root),
        rules=rules, planner_settings=planner.load_settings(config.root), power=power, lane_holds=holds,
    )
    state = power.status(now)
    caps = []
    for name in sorted(rules.lanes):
        cap = lane_cap(rules.lanes[name], now)
        if cap is not None and rules.lanes[name].max_effort_until is not None:
            caps.append(cap[1])
    page = statuspage.build_page(
        config,
        now=now,
        rows=rows,
        groups=settings.groups,
        queue_groups=groups,
        report_data=built.data,
        samples=load_samples(history_path(config.state_dir), since=now - timedelta(hours=hours)),
        hours=hours,
        full_power=state.describe() if state is not None else "off",
        effort_caps=caps,
        lane_holds=holds,
        last_report=last_report,
        notes=notes,
        tz=timezone.utc if ctx.args.utc else datetime.now().astimezone().tzinfo,
    )
    text = statuspage.render_html(page)
    target = ctx.args.html
    if target == "-":
        ctx.say(text.rstrip("\n"))
        return EXIT_OK
    path = Path(target)
    if not path.is_absolute():
        path = Path.cwd() / path
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(text, encoding="utf-8", newline="\n")
        os.replace(temporary, path)
    except OSError as exc:
        ctx.complain(f"trefoil: cannot write {path}: {exc}")
        return EXIT_USAGE
    ctx.say(f"status page written to {path}")
    return EXIT_OK
