"""The opt-in rendering test: every lane builds a 3D viewer for the same recorded match.

It costs each lane real quota, so nothing runs it by default. ``spec`` is the brief every lane
gets, word for word the same; ``check`` reads a returned ``viewer.html`` without running it;
``harness`` builds one page that runs every lane's viewer side by side in the owner's browser
and measures what a machine can measure: whether it runs, frames per second, and whether the
positions it says it draws match the record. How good it looks is for the owner's eyes."""

from __future__ import annotations

import html
import json
import re
from typing import Any

from trefoil.arena.replay3d import embed

MAX_BYTES = 400_000
SEEKS = 6
_ALLOWED_URLS = ("http://www.w3.org/",)  # XML namespace names: identifiers, never fetched
_URL = re.compile(r"""(?:https?:|wss?:|ftp:)//[^\s"'<>)]+""", re.I)
_ATTR = re.compile(r"""\b(src|href|action|poster)\s*=\s*["']([^"']+)["']""", re.I)
_FILE = re.compile(r"""^(?:\.{0,2}/)?[\w.~/-]+\.[a-z0-9]{1,5}(?:[?#].*)?$""", re.I)  # looks like a file, not like code
_RELATIVE = re.compile(r"""["'(]\s*//[a-z0-9-]+(?:\.[a-z0-9-]+)+[/"')]""", re.I)
_INLINE = ("data:", "#", "blob:", "javascript:", "about:")
_CALLS = ("fetch(", "XMLHttpRequest", "WebSocket(", "EventSource(", "sendBeacon(", "importScripts(", "import(")


def spec(record: dict[str, Any]) -> str:
    """The brief for the rendering test, the same for every lane."""
    size = record["static"]["size"]
    sample = {
        "game": record["game"], "seed": record["seed"], "labels": record["labels"],
        "static": {**record["static"], "map": [[record["static"]["map"][0][0], "..."], "..."]},
        "frames": [record["frames"][min(1, len(record["frames"]) - 1)], "..."],
        "events": record["events"][:2] + ["..."],
    }
    return f"""# Rendering test: a 3D viewer for one recorded match

Build **one file, `viewer.html`**, that shows the recorded match below in 3D. Every lane gets this same
brief and the same record. The file is opened in a browser by a harness that puts the record in
`window.ARENA_RECORD` before any of your scripts run.

## Hard requirements

1. One self-contained HTML file of at most {MAX_BYTES:,} bytes: inline CSS and JavaScript only. No network
   of any kind (no CDN, no fonts, no images by URL, no `fetch`), no other files, no libraries you do not
   paste in. The harness blocks the network; a viewer that needs it shows nothing.
2. Draw on a `<canvas>` (WebGL or 2D) in real 3D with perspective: the {size[2]} levels stacked, walls,
   cover, shops, cabinets, stairs, coin piles, lying weapons, the {len(record['labels'])} seats, shots, and the
   exit from the frame it appears.
3. Read the match only from `window.ARENA_RECORD`. Do not copy the record into the file.
4. Define two global functions:
   - `window.arenaSeek(frame)`: show frame `frame` (an integer from 0 to {len(record['frames']) - 1} here; in
     general `ARENA_RECORD.frames.length - 1`), synchronously or by the next animation frame.
   - `window.arenaState()`: return what you are drawing now, as
     `{{"frame": n, "agents": [{{"id": 0, "x": 3, "y": 4, "z": 0, "alive": true}}, ...]}}`: one entry per seat,
     `id` the seat number, `x, y, z` the seat's cell in **record coordinates** for that frame (not screen
     or world coordinates), `alive` false only when the seat's status is `"dead"`.
5. Let a person orbit the camera with the mouse, zoom with the wheel, and play, pause and scrub the match.
6. It must work when opened inside a sandboxed `<iframe>` (inline scripts allowed, nothing else): no
   `localStorage`, no `eval` or `new Function`, no workers, no pop-ups, no assumptions about the window
   size.

## The record

`ARENA_RECORD` is JSON of this shape ("..." marks where it is cut short here):

```json
{json.dumps(sample, indent=1)[:2600]}
```

- `static.size` is `[width, depth, levels]`; `static.map[z][y]` is a string with one character per `x`:
  `#` wall, `.` floor, `c` cover, `S` shop, `H` cabinet, `u` stairs up, `d` stairs down, `b` both.
- `frames[0]` is the start; `frames[n]` is the position after round `n`. A position is `[x, y, z]` with `z`
  the level. `coins` are `[x, y, z, value]`, `weapons` `[x, y, z, kind]`. A seat's `status` is `"in"`,
  `"out"` (left through the exit) or `"dead"`; `hidden` means it sits in a cabinet.
- `frames[n].shots` are the shots of round `n`: `from` and `to` cells and whether it `hit`.
- `frames[n].exit` is `null` until the exit opens, then `{{"pos": [x, y, z], "closes": round}}`.
- `events` are short texts with the `frame` they belong to.

## How it is judged

A machine checks: the file passes a static check (size, no URLs, a canvas, the two functions); it loads
without a script error; how many animation frames per second the page keeps while your viewer runs; and,
after `arenaSeek` to {SEEKS} frames spread over the match, whether `arenaState()` matches the record. A
person then looks at all viewers side by side and judges clarity and looks. Namespace names such as
`http://www.w3.org/2000/svg` are allowed; every other URL fails the static check.
"""


def check(page: str) -> list[str]:
    """Problems found by reading ``viewer.html`` without running it; an empty list when there are none."""
    problems: list[str] = []
    size = len(page.encode("utf-8"))
    if size > MAX_BYTES:
        problems.append(f"file is {size:,} bytes; the cap is {MAX_BYTES:,}")
    urls = sorted({url for url in _URL.findall(page) if not url.startswith(_ALLOWED_URLS)})
    if urls:
        problems.append("network URLs: " + ", ".join(urls[:5]))
    outside = sorted({
        f"{name}={value[:60]}" for name, value in _ATTR.findall(page)
        if not value.lower().startswith(_INLINE) and _FILE.match(value)
    })
    if outside:
        problems.append("external files: " + ", ".join(outside[:5]))
    if _RELATIVE.search(page):
        problems.append("a protocol-relative URL (//host/...)")
    calls = [call for call in _CALLS if call in page]
    if calls:
        problems.append("network calls: " + ", ".join(calls))
    if not re.search(r"<canvas\b|createElement\(\s*[\"']canvas[\"']\s*\)", page, re.I):
        problems.append("no <canvas>")
    for name in ("arenaSeek", "arenaState"):
        if name not in page:
            problems.append(f"window.{name} is not defined")
    if "ARENA_RECORD" not in page:
        problems.append("window.ARENA_RECORD is never read")
    return problems


def seek_frames(count: int) -> list[int]:
    """The frames the harness seeks to: spread evenly, first and last included."""
    if count <= SEEKS:
        return list(range(count))
    return sorted({round(index * (count - 1) / (SEEKS - 1)) for index in range(SEEKS)})


def prepare(page: str, record: dict[str, Any], token: str) -> str:
    """``page`` with the harness's prelude put first in its head: a policy that blocks the network,
    the record in ``window.ARENA_RECORD``, and the probe that reports to the harness."""
    probe = _PROBE.replace("__TOKEN__", token).replace("__FRAMES__", json.dumps(seek_frames(len(record["frames"]))))
    prelude = (
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; script-src \'unsafe-inline\'; '
        "style-src 'unsafe-inline'; img-src data: blob:; font-src data:\">"
        f"<script>window.ARENA_RECORD = {embed(record)};\n"
        f"{probe}</script>"
    )
    for pattern in (r"<head\b[^>]*>", r"<html\b[^>]*>", r"<!doctype[^>]*>"):
        match = re.search(pattern, page, re.I)
        if match:
            return page[:match.end()] + prelude + page[match.end():]
    return prelude + page


def harness(record: dict[str, Any], entries: dict[str, str]) -> str:
    """One self-contained page that runs every lane's viewer and shows what it measured.

    Each viewer runs in a sandboxed frame (scripts only, no network, no access to this page) and
    reports through ``postMessage``. Nothing is written anywhere: the page is for looking at."""
    lanes = []
    for number, (lane, page) in enumerate(entries.items()):
        token = f"lane{number}"
        lanes.append({
            "lane": lane, "token": token, "bytes": len(page.encode("utf-8")), "problems": check(page),
            "srcdoc": prepare(page, record, token),
        })
    expected = {
        str(frame): [
            {"id": seat, "x": info["pos"][0], "y": info["pos"][1], "z": info["pos"][2],
                "alive": info["status"] != "dead"}
            for seat, info in enumerate(record["frames"][frame]["seats"])
        ]
        for frame in seek_frames(len(record["frames"]))
    }
    title = html.escape(f"Rendering test: {record.get('game', 'match')}, seed {record.get('seed', '?')}")
    return (
        _HARNESS.replace("__TITLE__", title).replace("__LANES__", embed(lanes)).replace("__EXPECTED__", embed(expected))
        .replace("__SCRIPT__", _HARNESS_SCRIPT)
    )


def probe_script() -> str:
    """The script the harness puts into every viewer (with its placeholders still in)."""
    return _PROBE


def harness_script() -> str:
    """The harness page's own script."""
    return _HARNESS_SCRIPT


_PROBE = r"""
(function () {
"use strict";
var TOKEN = "__TOKEN__", FRAMES = __FRAMES__, done = false;
function send(message) { message.token = TOKEN; try { window.parent.postMessage(message, "*");
    } catch (error) { /* alone */ } }
window.addEventListener("error", function (event) { send({type: "error", text: String(event.message || event.error ||
    "error")}); });
window.addEventListener("unhandledrejection", function (event) { send({type: "error",
    text: "rejected: " + String(event.reason)}); });
function plain(value) { return JSON.parse(JSON.stringify(value === undefined ? null : value)); }
function states(fps) {
  var out = [], index = 0;
  function next() {
    if (index >= FRAMES.length) {
      done = true;
      send({type: "report", fps: fps, states: out, seek: typeof window.arenaSeek === "function",
          state: typeof window.arenaState === "function",
            canvas: document.getElementsByTagName("canvas").length});
      return;
    }
    var frame = FRAMES[index++];
    try { window.arenaSeek(frame); } catch (error) { out.push({frame: frame, error: String(error)}); next(); return; }
    window.requestAnimationFrame(function () {
      window.requestAnimationFrame(function () {
        try { out.push({frame: frame, state: plain(window.arenaState())}); } catch (error) { out.push({frame: frame,
            error: String(error)}); }
        next();
      });
    });
  }
  next();
}
window.addEventListener("load", function () {
  window.setTimeout(function () {
    var count = 0, began = performance.now();
    function tick(now) {
      count += 1;
      if (now - began < 2000) window.requestAnimationFrame(tick);
      else states(Math.round(count * 10000 / (now - began)) / 10);
    }
    window.requestAnimationFrame(tick);
  }, 600);
  window.setTimeout(function () { if (!done) send({type: "stalled"}); }, 12000);
});
})();
"""

_HARNESS = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
body { margin: 0; padding: 16px; background: #10141a; color: #d7dde5; font: 14px/1.45 system-ui, sans-serif; }
h1 { font-size: 18px; margin: 0 0 4px; }
p { margin: 0 0 12px; color: #9aa6b4; max-width: 70em; }
table { border-collapse: collapse; margin: 0 0 16px; }
th, td { text-align: left; padding: 5px 12px; border-bottom: 1px solid #2b3542; vertical-align: top; }
th { color: #9aa6b4; font-weight: 600; }
.ok { color: #6fcf6f; } .bad { color: #ff7b72; } .wait { color: #d9b44a; }
#frames { display: grid; grid-template-columns: repeat(auto-fit, minmax(420px, 1fr)); gap: 12px; }
figure { margin: 0; background: #161c24; border: 1px solid #2b3542; }
figcaption { padding: 6px 10px; font-weight: 600; }
iframe { display: block; width: 100%; height: 420px; border: 0; background: #000; }
</style>
</head>
<body>
<h1>__TITLE__</h1>
<p>Every viewer below runs in its own sandboxed frame with the network blocked. The table fills in after
a few seconds: keep this tab in front and all frames on screen while it measures, because a browser slows
frames it is not showing. Frames per second cannot exceed the screen's refresh rate. Nothing is saved.</p>
<table><thead><tr><th>Lane</th><th>Runs</th><th>Frames per second</th><th>States that match</th><th>Size</th>
<th>Static check</th><th>Script errors</th></tr></thead><tbody id="rows"></tbody></table>
<div id="frames"></div>
<script type="application/json" id="lanes">__LANES__</script>
<script type="application/json" id="expected">__EXPECTED__</script>
<script>
__SCRIPT__
</script>
</body>
</html>
"""

_HARNESS_SCRIPT = r"""
(function () {
"use strict";
// Share of sought frames whose reported agents equal the record's: same frame number, one entry
// per seat, cell coordinates within 0.01, the same ``alive``.
function matches(expected, states) {
  var good = 0, total = Object.keys(expected).length;
  (states || []).forEach(function (entry) {
    var want = expected[String(entry.frame)], got = entry.state;
    if (!want || !got || got.frame !== entry.frame || !Array.isArray(got.agents) ||
        got.agents.length !== want.length) return;
    var by = {};
    got.agents.forEach(function (agent) { if (agent) by[agent.id] = agent; });
    var same = want.every(function (agent) {
      var other = by[agent.id];
      return !!other && Math.abs(other.x - agent.x) < 0.01 && Math.abs(other.y - agent.y) < 0.01 &&
          Math.abs(other.z - agent.z) < 0.01 &&
        !!other.alive === agent.alive;
    });
    if (same) good += 1;
  });
  return {good: good, total: total};
}

function start() {
  var lanes = JSON.parse(document.getElementById("lanes").textContent);
  var expected = JSON.parse(document.getElementById("expected").textContent);
  var rows = document.getElementById("rows"), frames = document.getElementById("frames"), state = {};
  function cell(row, text, kind) { var td = document.createElement("td"); td.textContent = text;
      if (kind) td.className = kind; row.appendChild(td); return td; }
  function render(lane) {
    var info = state[lane.token], row = info.row;
    row.textContent = "";
    cell(row, lane.lane);
    if (!info.report && !info.stalled) cell(row, "measuring", "wait");
    else if (info.stalled && !info.report) cell(row, "no report", "bad");
    else cell(row, info.report.seek && info.report.state && info.report.canvas > 0 &&
        !info.errors.length ? "yes" : "with problems",
              info.report.seek && info.report.state && info.report.canvas > 0 && !info.errors.length ? "ok" : "bad");
    cell(row, info.report ? String(info.report.fps) : "");
    if (info.report) { var m = matches(expected, info.report.states); cell(row, m.good + " of " + m.total,
        m.good === m.total ? "ok" : "bad"); } else cell(row, "");
    cell(row, Math.round(lane.bytes / 102.4) / 10 + " KB");
    cell(row, lane.problems.length ? lane.problems.join("; ") : "clean", lane.problems.length ? "bad" : "ok");
    cell(row, info.errors.length ? info.errors.slice(0, 3).join("; ") : "none", info.errors.length ? "bad" : "ok");
  }
  lanes.forEach(function (lane) {
    var figure = document.createElement("figure"), caption = document.createElement("figcaption"),
        frame = document.createElement("iframe");
    caption.textContent = lane.lane;
    frame.setAttribute("sandbox", "allow-scripts");
    frame.setAttribute("title", lane.lane);
    frame.srcdoc = lane.srcdoc;
    figure.appendChild(caption); figure.appendChild(frame); frames.appendChild(figure);
    state[lane.token] = {row: rows.insertRow(), frame: frame, errors: [], report: null, stalled: false};
    render(lane);
  });
  window.addEventListener("message", function (event) {
    var data = event.data;
    if (!data || typeof data !== "object") return;
    lanes.forEach(function (lane) {
      var info = state[lane.token];
      if (data.token !== lane.token || event.source !== info.frame.contentWindow) return;
      if (data.type === "error") info.errors.push(String(data.text).slice(0, 200));
      else if (data.type === "report" && !info.report) info.report = data;
      else if (data.type === "stalled") info.stalled = true;
      render(lane);
    });
  });
}

if (typeof module !== "undefined" && module.exports) module.exports = {matches: matches};
if (typeof document !== "undefined") start();
})();
"""
