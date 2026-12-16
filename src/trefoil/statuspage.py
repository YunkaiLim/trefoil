"""``trefoil gov status --html FILE``: one self-contained status page.

``build_page`` gathers what the page shows from data the caller already read (the
decision log, the external queue, the owner's report data, the hardware history), and
``render_html`` turns it into one HTML file: no network, no script, no external file.
It reads on a phone (one column, wrapping text, tables that scroll sideways) and
follows the system's light or dark setting through ``prefers-color-scheme``. The
hardware trend is drawn as inline SVG, one small chart per measure, each with the
owner's absolute limit as a dashed line.

Both functions are pure, so the page can be tested against a stored snapshot.
"""

from __future__ import annotations

import html
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any

from trefoil.config import Config
from trefoil.executors.pueue import GroupState
from trefoil.hardware.history import Sample
from trefoil.timeutil import from_iso

COUNT_COLUMNS = ("running", "paused", "held", "stashed", "queued", "scheduled")  # report.COUNT_STATES
OPTIONAL_COLUMNS = ("scheduled",)  # shown only when the lane has one
MAX_POINTS = 240  # points per chart; more samples are folded into buckets (the worst reading of each)
TABLE_ROWS = 48  # rows in the readings table under the charts

# chart geometry, in SVG user units (the SVG scales to the page width)
_W, _H = 640, 150
_LEFT, _RIGHT, _TOP, _BOTTOM = 46, 14, 14, 24


@dataclass(frozen=True)
class LaneView:
    name: str
    groups: tuple[tuple[str, int | None, str], ...]  # (group, parallel, queue status of the group)
    max_parallel: int | None
    account: str = ""
    account_cap: int | None = None
    scaled_cap: int | None = None  # the newest "scale" event of the decision log, when lane scaling exists
    scaled_why: str = ""
    scaled_at: datetime | None = None
    counts: Mapping[str, int] = field(default_factory=dict)
    hold_until: datetime | None = None  # Trefoil holds new starts on the lane until then
    enabled: bool = True


@dataclass(frozen=True)
class HeldTask:
    id: str
    lane: str
    state: str
    label: str
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class Limits:
    cpu_percent: float = 0.0  # the averaged CPU limit; 0: none
    ram_free_mb_min: float = 0.0
    vram_used_mb_max: float = 0.0


@dataclass(frozen=True)
class StatusPage:
    now: datetime
    tz: tzinfo
    lanes: tuple[LaneView, ...]
    held: tuple[HeldTask, ...]
    quota: tuple[Mapping[str, Any], ...]
    samples: tuple[Sample, ...]
    hours: float
    limits: Limits
    full_power: str
    effort_caps: tuple[str, ...] = ()
    last_record: datetime | None = None
    last_record_mode: str = ""
    last_report: datetime | None = None
    notes: tuple[str, ...] = ()


def build_page(
    config: Config,
    *,
    now: datetime,
    rows: Iterable[Mapping[str, Any]],
    groups: Mapping[str, str],
    queue_groups: Mapping[str, GroupState],
    report_data: Mapping[str, Any],
    samples: Sequence[Sample],
    hours: float,
    full_power: str,
    effort_caps: Iterable[str] = (),
    lane_holds: Mapping[str, datetime] | None = None,
    last_report: datetime | None = None,
    notes: Iterable[str] = (),
    tz: tzinfo | None = None,
) -> StatusPage:
    """The page's content. ``groups`` maps external groups to lanes (``[governor.groups]``);
    ``queue_groups`` is what the queue says about each group; ``report_data`` is
    ``compose_report(...).data`` (lane counts, held tasks and their reasons, quota)."""
    rows = list(rows)
    tz = tz or now.tzinfo or timezone.utc
    last_record, last_mode = None, ""
    scale: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        moment = _moment(row.get("at"))
        if moment is not None and (last_record is None or moment >= last_record):
            last_record, last_mode = moment, str(row.get("mode") or "")
        if row.get("event") == "scale" and isinstance(row.get("lane"), str):
            scale[row["lane"]] = row
    counts = report_data.get("lanes") or {}
    names = sorted(set(groups.values()) | set(counts))
    lanes = []
    for name in names:
        lane = config.lanes.get(name)
        account = lane.account if lane is not None else ""
        account_cap = config.accounts[account].max_parallel if account and account in config.accounts else None
        scaled = scale.get(name, {})
        scaled_cap = scaled.get("cap")
        members = tuple(
            (group, getattr(queue_groups.get(group), "parallel", None), getattr(queue_groups.get(group), "status", ""))
            for group, mapped in sorted(groups.items()) if mapped == name
        )
        until = (lane_holds or {}).get(name)
        lanes.append(LaneView(
            name=name,
            groups=members,
            max_parallel=lane.max_parallel if lane is not None else None,
            account=account,
            account_cap=account_cap,
            scaled_cap=scaled_cap if isinstance(scaled_cap, int) and not isinstance(scaled_cap, bool) else None,
            scaled_why=str(scaled.get("why") or ""),
            scaled_at=_moment(scaled.get("at")),
            counts={column: int((counts.get(name) or {}).get(column, 0)) for column in COUNT_COLUMNS},
            hold_until=until if until is not None and until > now else None,
            enabled=lane.enabled if lane is not None else True,
        ))
    held = tuple(sorted(
        (HeldTask(id=str(item.get("id", "")), lane=str(item.get("lane") or ""), state=str(item.get("state") or ""),
                  label=str(item.get("label") or ""), reasons=tuple(str(text) for text in item.get("reasons") or ()))
         for item in report_data.get("held") or ()),
        key=lambda task: (task.lane, _id_key(task.id)),
    ))
    thresholds = config.thresholds
    limits = Limits(
        cpu_percent=thresholds.cpu_avg_percent_max or thresholds.cpu_percent,
        ram_free_mb_min=thresholds.ram_free_mb_min,
        vram_used_mb_max=thresholds.gpu_vram_used_mb_max,
    )
    start = now - timedelta(hours=hours)
    return StatusPage(
        now=now,
        tz=tz,
        lanes=tuple(lanes),
        held=held,
        quota=tuple(report_data.get("quota") or ()),
        samples=tuple(sample for sample in samples if start <= sample.at <= now),
        hours=hours,
        limits=limits,
        full_power=full_power,
        effort_caps=tuple(effort_caps),
        last_record=last_record,
        last_record_mode=last_mode,
        last_report=last_report,
        notes=tuple(note for note in notes if note) + tuple(str(note) for note in report_data.get("notes") or ()),
    )


# -- rendering -------------------------------------------------------------------------------------

_CSS = """
:root{color-scheme:light dark;--bg:#ffffff;--panel:#f5f5f3;--text:#191919;--muted:#666666;--line:#dcdcd8;
--grid:#e6e6e3;--series:#257de0;--limit:#666666;--mark:#191919}
@media (prefers-color-scheme:dark){:root{--bg:#191919;--panel:#222221;--text:#efefef;--muted:#9c9c9c;
--line:#3a3a38;--grid:#2e2e2d;--series:#338ced;--limit:#9c9c9c;--mark:#efefef}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,
"Noto Sans","PingFang SC","Microsoft YaHei",sans-serif;-webkit-text-size-adjust:100%}
main{max-width:960px;margin:0 auto;padding:16px}
h1{font-size:1.35rem;margin:0 0 4px}
h2{font-size:1.1rem;margin:28px 0 8px;padding-bottom:4px;border-bottom:1px solid var(--line)}
h3{font-size:1rem;margin:0 0 6px}
p{margin:4px 0}
.muted{color:var(--muted)}
.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:6px 16px;margin:10px 0}
.facts div{background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:8px 10px}
.facts b{display:block;font-size:.8rem;font-weight:600;color:var(--muted)}
.lanes{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px}
.lane{background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:10px 12px}
.counts{display:grid;grid-template-columns:repeat(5,1fr);gap:4px;margin:8px 0;text-align:center}
.counts span{display:block;font-size:1.25rem;font-weight:600;font-variant-numeric:tabular-nums}
.counts small{color:var(--muted);font-size:.75rem}
ul{margin:4px 0;padding-left:20px}
li{margin:2px 0;overflow-wrap:anywhere}
.held>li{margin:8px 0}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:4px 8px;border-bottom:1px solid var(--line);white-space:nowrap}
th{font-size:.8rem;color:var(--muted);font-weight:600}
td.num,th.num{text-align:right}
.chart{margin:12px 0 18px}
.chart svg{display:block;width:100%;height:auto}
.chart .axis{fill:var(--muted);font-size:11px}
.chart .grid{stroke:var(--grid);stroke-width:1}
.chart .trace{fill:none;stroke:var(--series);stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
.chart .limit{stroke:var(--limit);stroke-width:1.5;stroke-dasharray:5 4}
.chart .limit-label{fill:var(--muted);font-size:11px}
.chart .now{fill:var(--series);stroke:var(--bg);stroke-width:2}
.chart .hit{fill:transparent}
.chart .hit:hover{fill:var(--series)}
details{margin:8px 0}
summary{cursor:pointer;color:var(--muted)}
code{font-family:ui-monospace,Consolas,monospace;font-size:.9em}
"""


def render_html(page: StatusPage) -> str:
    """The whole page as text. Every value from the log or the queue is escaped."""
    zone = _zone_label(page.now.astimezone(page.tz))
    parts = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta name="color-scheme" content="light dark">',
        f"<title>Trefoil governor status, {_e(_when(page.now, page.tz))}</title>",
        f"<style>{_CSS.strip()}</style>",
        "</head>",
        "<body>",
        "<main>",
        "<h1>Trefoil governor status</h1>",
        f'<p class="muted">Made {_e(_when(page.now, page.tz))}. A snapshot: it does not refresh. '
        f"Times are in {_e(zone)}.</p>",
        '<div class="facts">',
        _fact("Last decision record", _when_or(page.last_record, page.tz, "none yet")
              + (f" ({page.last_record_mode} mode)" if page.last_record_mode else "")),
        _fact("Last report", _when_or(page.last_report, page.tz, "none yet")),
        _fact("Full power", page.full_power),
        "</div>",
    ]
    for note in page.notes:
        parts.append(f'<p class="muted">Note: {_e(note)}</p>')
    parts += _lanes(page)
    parts += _held(page)
    parts += _hardware(page)
    parts += _quota(page)
    parts += _modes(page)
    parts += ["</main>", "</body>", "</html>", ""]
    return "\n".join(parts)


def _fact(name: str, value: str) -> str:
    return f"<div><b>{_e(name)}</b>{_e(value)}</div>"


def _lanes(page: StatusPage) -> list[str]:
    parts = ["<h2>Lanes</h2>"]
    if not page.lanes:
        return parts + ['<p class="muted">No governed lanes: map queue groups to lanes in <code>[governor.groups]</code>.</p>']
    parts.append('<div class="lanes">')
    for lane in page.lanes:
        caps = [f"cap {lane.max_parallel}" if lane.max_parallel is not None else "no lane cap"]
        if lane.scaled_cap is not None:
            caps.append(f"scaled to {lane.scaled_cap}")
        if lane.account_cap is not None:
            caps.append(f"account {lane.account} cap {lane.account_cap}")
        if not lane.enabled:
            caps.append("disabled")
        parts.append('<section class="lane">')
        parts.append(f"<h3>{_e(lane.name)} <span class=\"muted\">{_e(', '.join(caps))}</span></h3>")
        parts.append('<div class="counts">' + "".join(
            f"<div><span>{lane.counts.get(column, 0)}</span><small>{column}</small></div>" for column in COUNT_COLUMNS
            if column not in OPTIONAL_COLUMNS or lane.counts.get(column, 0)
        ) + "</div>")
        for group, parallel, status in lane.groups:
            bits = [f"parallel {parallel}" if parallel is not None else "parallel unknown"]
            if status:
                bits.append(status.lower())
            parts.append(f'<p class="muted">queue group {_e(group)}: {_e(", ".join(bits))}</p>')
        if lane.scaled_cap is not None and lane.scaled_why:
            parts.append(f'<p class="muted">scaled {_e(_when_or(lane.scaled_at, page.tz, ""))}: {_e(lane.scaled_why)}</p>')
        if lane.hold_until is not None:
            parts.append(f"<p>New starts held until {_e(_when(lane.hold_until, page.tz))}.</p>")
        parts.append("</section>")
    parts.append("</div>")
    return parts


def _held(page: StatusPage) -> list[str]:
    parts = [f"<h2>Held tasks ({len(page.held)})</h2>"]
    if not page.held:
        return parts + ['<p class="muted">Nothing is held.</p>']
    parts.append('<ul class="held">')
    for task in page.held:
        title = f"#{task.id} {task.lane}" + (f" {task.label}" if task.label else "") + (f" ({task.state})" if task.state else "")
        reasons = "".join(f"<li>{_e(reason)}</li>" for reason in task.reasons) or '<li class="muted">no reason on record</li>'
        parts.append(f"<li><b>{_e(title)}</b><ul>{reasons}</ul></li>")
    parts.append("</ul>")
    return parts


@dataclass(frozen=True)
class _Series:
    title: str
    unit: str
    points: tuple[tuple[datetime, float], ...]
    top: float
    limit: float  # 0: none
    limit_label: str
    worst: str  # "max" when a high reading is the bad one (CPU, used VRAM), "min" when a low one is (free RAM)
    digits: int


def _hardware(page: StatusPage) -> list[str]:
    hours = f"{page.hours:g}"
    parts = [f"<h2>Hardware, last {hours} h</h2>"]
    samples = page.samples
    if not samples:
        return parts + [f'<p class="muted">No readings in the last {hours} h. Readings are stored while '
                        "<code>trefoil gov shadow</code> or <code>trefoil gov run</code> runs.</p>"]
    start = page.now - timedelta(hours=page.hours)
    bucket = (page.hours * 3600.0) / MAX_POINTS if len(samples) > MAX_POINTS else 0.0
    limits = page.limits
    series = []
    cpu = _fold([(s.at, s.cpu) for s in samples if s.cpu is not None], start, bucket, True)
    series.append(_Series("CPU, averaged", "%", cpu, 100.0, limits.cpu_percent, "limit", "max", 0))
    ram = _fold([(s.at, s.ram_free_mb / 1024) for s in samples if s.ram_free_mb is not None], start, bucket, False)
    ram_top = max([s.ram_total_mb / 1024 for s in samples if s.ram_total_mb] + [v for _, v in ram] + [1.0])
    series.append(_Series("Free RAM", "GB", ram, ram_top, limits.ram_free_mb_min / 1024, "minimum free", "min", 1))
    vram = _fold([(s.at, s.vram_used_mb / 1024) for s in samples if s.vram_used_mb is not None], start, bucket, True)
    if vram:
        vram_top = max([s.vram_total_mb / 1024 for s in samples if s.vram_total_mb] + [v for _, v in vram] + [1.0])
        series.append(_Series("Used VRAM, busiest GPU", "GB", vram, vram_top, limits.vram_used_mb_max / 1024,
                              "maximum used", "max", 1))
    count = len(samples)
    parts.append(f'<p class="muted">{count} reading{"s" if count != 1 else ""}'
                 + (f", folded into {bucket / 60:g}-minute buckets that keep the worst reading of each" if bucket else "")
                 + ". A dashed line is the owner's absolute limit; a gap means no readings.</p>")
    for item in series:
        parts.append(_chart(item, start, page.now, page.tz))
    if not vram:
        parts.append('<p class="muted">No GPU readings in this window.</p>')
    parts += _readings_table(samples, bool(vram), page.tz)
    return parts


def _fold(points: list[tuple[datetime, float]], start: datetime, bucket: float, keep_high: bool,
          ) -> tuple[tuple[datetime, float], ...]:
    """Without a bucket, the points as they are; with one, the worst point of each bucket:
    the highest for CPU and used VRAM, the lowest for free RAM (``keep_high`` False)."""
    if not bucket:
        return tuple(points)
    chosen: dict[int, tuple[datetime, float]] = {}
    for moment, value in points:
        key = min(int((moment - start).total_seconds() // bucket), MAX_POINTS - 1)  # a reading at the very end
        if key not in chosen or (value > chosen[key][1] if keep_high else value < chosen[key][1]):
            chosen[key] = (moment, value)
    return tuple(chosen[key] for key in sorted(chosen))


def _chart(series: _Series, start: datetime, end: datetime, tz: tzinfo) -> str:
    width, height = _W - _LEFT - _RIGHT, _H - _TOP - _BOTTOM
    span = max((end - start).total_seconds(), 1.0)
    top = max(series.top, series.limit * 1.1 if series.limit else 0.0, 1e-9)

    def x(moment: datetime) -> float:
        return _LEFT + width * min(max((moment - start).total_seconds() / span, 0.0), 1.0)

    def y(value: float) -> float:
        return _TOP + height * (1.0 - min(max(value / top, 0.0), 1.0))

    fmt = f"{{:.{series.digits}f}}"
    latest = series.points[-1] if series.points else None
    over = False
    if latest is not None and series.limit:
        over = latest[1] > series.limit if series.worst == "max" else latest[1] < series.limit
    head = f"{series.title}: " + (f"{fmt.format(latest[1])} {series.unit} now" if latest else "no readings")
    if series.limit:
        head += f", {series.limit_label} {fmt.format(series.limit)} {series.unit}"
        if over:
            head += " (past the limit)"
    label = f"{series.title} over the last {span / 3600:g} hours, " + (
        f"from {fmt.format(min(v for _, v in series.points))} to {fmt.format(max(v for _, v in series.points))} {series.unit}"
        if series.points else "no readings")
    out = [f'<div class="chart"><h3>{_e(head)}</h3>',
           f'<svg viewBox="0 0 {_W} {_H}" role="img" aria-label="{_e(label)}">']
    for fraction in (0.0, 0.5, 1.0):
        value = top * fraction
        level = y(value)
        out.append(f'<line class="grid" x1="{_LEFT}" y1="{level:.1f}" x2="{_W - _RIGHT}" y2="{level:.1f}"/>')
        out.append(f'<text class="axis" x="{_LEFT - 6}" y="{level + 4:.1f}" text-anchor="end">'
                   f"{_e(fmt.format(value) if series.digits else f'{value:.0f}')}</text>")
    for fraction, anchor in ((0.0, "start"), (0.5, "middle"), (1.0, "end")):
        moment = start + (end - start) * fraction
        out.append(f'<text class="axis" x="{_LEFT + width * fraction:.1f}" y="{_H - 6}" text-anchor="{anchor}">'
                   f"{_e(moment.astimezone(tz).strftime('%H:%M'))}</text>")
    if series.limit:
        level = y(series.limit)
        out.append(f'<line class="limit" x1="{_LEFT}" y1="{level:.1f}" x2="{_W - _RIGHT}" y2="{level:.1f}"/>')
        out.append(f'<text class="limit-label" x="{_W - _RIGHT}" y="{level - 4:.1f}" text-anchor="end">'
                   f"{_e(series.limit_label)} {_e(fmt.format(series.limit))} {_e(series.unit)}</text>")
    for run in _runs(series.points):
        path = " ".join(f"{'M' if index == 0 else 'L'}{x(moment):.1f} {y(value):.1f}" for index, (moment, value) in enumerate(run))
        if len(run) == 1:
            moment, value = run[0]
            out.append(f'<circle class="now" cx="{x(moment):.1f}" cy="{y(value):.1f}" r="2.5"/>')
        else:
            out.append(f'<path class="trace" d="{path}"/>')
    for moment, value in series.points:
        out.append(f'<circle class="hit" cx="{x(moment):.1f}" cy="{y(value):.1f}" r="4"><title>'
                   f"{_e(moment.astimezone(tz).strftime('%H:%M'))} {_e(fmt.format(value))} {_e(series.unit)}</title></circle>")
    if latest is not None:
        out.append(f'<circle class="now" cx="{x(latest[0]):.1f}" cy="{y(latest[1]):.1f}" r="4"/>')
    out.append("</svg></div>")
    return "\n".join(out)


def _runs(points: Sequence[tuple[datetime, float]]) -> list[list[tuple[datetime, float]]]:
    """Split where readings stop for a while, so a gap is drawn as a gap, not a slope."""
    if not points:
        return []
    gaps = sorted((b[0] - a[0]).total_seconds() for a, b in zip(points, points[1:]))
    usual = gaps[len(gaps) // 2] if gaps else 0.0
    allowed = max(3 * usual, 300.0)
    runs = [[points[0]]]
    for previous, point in zip(points, points[1:]):
        if (point[0] - previous[0]).total_seconds() > allowed:
            runs.append([])
        runs[-1].append(point)
    return runs


def _readings_table(samples: Sequence[Sample], with_vram: bool, tz: tzinfo) -> list[str]:
    """The newest readings as they were stored (not folded), for exact values."""
    newest = list(reversed(samples))[:TABLE_ROWS]
    if not newest:
        return []
    head = '<th class="num">CPU (%)</th><th class="num">Free RAM (GB)</th>'
    if with_vram:
        head += '<th class="num">Used VRAM (GB)</th>'
    rows = []
    for sample in newest:
        cells = [_fixed(sample.cpu, 0), _fixed(None if sample.ram_free_mb is None else sample.ram_free_mb / 1024, 1)]
        if with_vram:
            cells.append(_fixed(None if sample.vram_used_mb is None else sample.vram_used_mb / 1024, 1))
        rows.append(f"<tr><td>{_e(sample.at.astimezone(tz).strftime('%H:%M:%S'))}</td>"
                    + "".join(f'<td class="num">{_e(cell)}</td>' for cell in cells) + "</tr>")
    return [f"<details><summary>The newest {len(newest)} readings as a table</summary>",
            f'<div class="scroll"><table><thead><tr><th>Time</th>{head}</tr></thead><tbody>',
            *rows, "</tbody></table></div></details>"]


def _fixed(value: float | None, digits: int) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def _quota(page: StatusPage) -> list[str]:
    parts = ["<h2>Quota windows</h2>"]
    if not page.quota:
        return parts + ['<p class="muted">No governed lane has a quota window (<code>[lanes.NAME.quota]</code>).</p>']
    parts.append('<div class="scroll"><table><thead><tr><th>Lane</th><th class="num">Left</th>'
                 '<th class="num">Used / budget (min)</th><th>Resets</th></tr></thead><tbody>')
    for entry in page.quota:
        resets = _moment(entry.get("resets_at"))
        minutes = entry.get("minutes_to_reset")
        when = _when_or(resets, page.tz, "-") + (f" (in {_duration(minutes)})" if isinstance(minutes, (int, float)) else "")
        parts.append(
            f"<tr><td>{_e(entry.get('lane', ''))}</td>"
            f"<td class=\"num\">{_e(_number(entry.get('left_minutes')))} min ({_e(_number(entry.get('left_percent')))}%)</td>"
            f"<td class=\"num\">{_e(_number(entry.get('used_minutes')))} / {_e(_number(entry.get('budget_minutes')))}</td>"
            f"<td>{_e(when)}</td></tr>"
        )
    parts.append("</tbody></table></div>")
    return parts


def _modes(page: StatusPage) -> list[str]:
    parts = ["<h2>Effort caps and holds</h2>"]
    items = list(page.effort_caps)
    items += [f"lane {lane.name} holds new starts until {_when(lane.hold_until, page.tz)}"
              for lane in page.lanes if lane.hold_until is not None]
    if not items:
        return parts + ['<p class="muted">No dated effort caps and no lane holds.</p>']
    return parts + ["<ul>", *(f"<li>{_e(item)}</li>" for item in items), "</ul>"]


# -- small helpers ---------------------------------------------------------------------------------


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _moment(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else None
    if not isinstance(value, str) or not value:
        return None
    try:
        return from_iso(value)
    except ValueError:
        return None


def _when(moment: datetime, tz: tzinfo) -> str:
    return moment.astimezone(tz).strftime("%Y-%m-%d %H:%M")


def _when_or(moment: datetime | None, tz: tzinfo, missing: str) -> str:
    return _when(moment, tz) if moment is not None else missing


def _zone_label(moment: datetime) -> str:
    offset = moment.utcoffset() or timedelta(0)
    if not offset:
        return "UTC"
    total = int(offset.total_seconds() // 60)
    sign = "+" if total >= 0 else "-"
    hours, minutes = divmod(abs(total), 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def _duration(minutes: float) -> str:
    minutes = max(0, int(round(minutes)))
    hours, rest = divmod(minutes, 60)
    return f"{hours} h {rest:02d} min" if hours else f"{rest} min"


def _number(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "-"
    return f"{value:g}"


def _id_key(text: str) -> tuple[int, str]:
    return (int(text), "") if text.isdigit() else (1 << 62, text)
