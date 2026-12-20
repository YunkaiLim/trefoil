"""A 3D replay of a recorded arena match as one self-contained HTML page.

The record is plain JSON::

    {"game": "raid", "seed": 7, "labels": ["claude", "codex", "antigravity"],
     "static": {"size": [w, d, h], "map": [[row, ...] per level], "sight": 6, "exit_open": 16},
     "frames": [{"round": n, "seats": [{"pos": [x, y, z], "hp", "armour", "coins", "weapon", "hidden",
                 "status"}], "coins": [[x, y, z, value]], "weapons": [[x, y, z, kind]],
                 "exit": {"pos", "closes"} | null, "shots": [{"seat", "target", "from", "to", "hit"}]}],
     "events": [{"frame": n, "kind", "text", "seat"?, "private"?}], "result": {...}}

Frame 0 is the starting position and frame n the position after round n. ``record`` builds one
from what a referee collects (``Game.snapshot`` after the start and after every ``apply``);
``trefoil.arena.games.raid.record_match`` plays a match with in-process bots and returns one.

The page draws with a 2D canvas and its own perspective projection: no library, no network.
The script keeps the geometry apart from the drawing, so the geometry can be run under Node."""

from __future__ import annotations

import html
import json
from typing import Any

MAP_KEY = "# wall  . floor  c cover  S shop  H cabinet  u/d/b stairs"


def record(
    game: str, seed: int, labels: list[str], snapshots: list[dict[str, Any]], events: list[dict[str,
        Any]] | None = None,
    result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A record from snapshots taken after the start and after every ``apply``.

    Snapshots with decisions still pending are dropped, so a frame is a whole round. ``events``
    are the referee's events, each with the index of the snapshot it came with under ``"at"``;
    they are moved to the frame that snapshot's round ended in."""
    frames: list[dict[str, Any]] = []
    frame_of: dict[int, int] = {}
    for index, snapshot in enumerate(snapshots):
        frame = snapshot["frame"]
        if not frame.get("pending"):
            frames.append(frame)
        frame_of[index] = max(0, len(frames) - 1)
    listed = [
        {"frame": frame_of.get(event.get("at", 0), 0), **{key: value for key, value in event.items() if key != "at"}}
        for event in events or ()
    ]
    return {
        "game": game, "seed": seed, "labels": list(labels), "static": snapshots[0]["static"], "frames": frames,
        "events": listed, "result": result,
    }


def embed(data: Any) -> str:
    """JSON that is safe inside a ``<script>`` element."""
    return json.dumps(data, separators=(",", ":")).replace("<", "\\u003c").replace("\u2028", "\\u2028")


def script() -> str:
    """The page's script, as written into it."""
    return _SCRIPT


def page(record: dict[str, Any]) -> str:
    """One self-contained HTML page that replays ``record`` in 3D."""
    title = html.escape(f"{record.get('game', 'match')} replay, seed {record.get('seed', '?')}")
    return (
        _PAGE.replace("__TITLE__", title).replace("__KEY__", html.escape(MAP_KEY))
        .replace("__SCRIPT__", _SCRIPT).replace("__RECORD__", embed(record))
    )


_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
html, body { margin: 0; height: 100%; background: #10141a; color: #d7dde5; font: 14px/1.4 system-ui, sans-serif; }
#wrap { display: flex; flex-direction: column; height: 100%; }
#top { display: flex; flex: 1; min-height: 0; }
#view { flex: 1; min-width: 0; position: relative; }
canvas { display: block; width: 100%; height: 100%; cursor: grab; touch-action: none; }
#side { width: 250px; padding: 10px 12px; background: #161c24; overflow: auto; box-sizing: border-box; }
#side h1 { font-size: 15px; margin: 0 0 8px; }
.seat { border-left: 4px solid #888; padding: 4px 8px; margin: 0 0 8px; background: #1c242e; }
.seat b { display: block; }
.seat.gone { opacity: 0.55; }
.bar { height: 5px; background: #2b3542; margin: 3px 0; }
.bar i { display: block; height: 100%; background: #6fcf6f; }
#bar { display: flex; gap: 8px; align-items: center; padding: 8px 12px; background: #161c24; flex-wrap: wrap; }
button, select { background: #263140; color: inherit; border: 1px solid #3a4758; border-radius: 4px; padding: 4px 10px;
  font: inherit; cursor: pointer; }
input[type=range] { flex: 1; min-width: 160px; }
#count { min-width: 150px; font-variant-numeric: tabular-nums; }
#events { padding: 6px 12px 10px; background: #161c24; min-height: 2.8em; color: #aab4c0; }
#key { color: #7d8896; font-size: 12px; margin-top: 10px; }
@media (max-width: 720px) { #side { display: none; } }
</style>
</head>
<body>
<div id="wrap">
  <div id="top">
    <div id="view"><canvas id="scene"></canvas></div>
    <div id="side"><h1 id="title">__TITLE__</h1><div id="seats"></div><div id="outcome"></div>
      <div id="key">__KEY__<br>Drag to orbit, wheel to zoom.</div></div>
  </div>
  <div id="bar">
    <button id="back" title="Step back">&#9664;</button>
    <button id="play">Play</button>
    <button id="next" title="Step forward">&#9654;</button>
    <input id="scrub" type="range" min="0" max="0" value="0" step="1">
    <span id="count"></span>
    <select id="speed" title="Speed"><option value="900">slow</option><option value="450" selected>normal</option>
      <option value="180">fast</option></select>
    <select id="levels" title="Levels shown"></select>
  </div>
  <div id="events"></div>
</div>
<script type="application/json" id="record">__RECORD__</script>
<script>
__SCRIPT__
</script>
</body>
</html>
"""

_SCRIPT = r"""
(function () {
"use strict";
var COLORS = ["#e4572e", "#17bebb", "#ffc914", "#b388eb", "#8bd450", "#f78fb3"];
var GAP = 3.4;
var TILES = {c: "#5b6b4a", S: "#3f6fb5", H: "#7a5a3a", u: "#8a7fb8", d: "#8a7fb8", b: "#8a7fb8"};

// Geometry that never changes: per level a floor slab, flat tiles and boxes, in world coordinates
// (x east, y up, z south), centred on the middle of the building.
function makeScene(record) {
  var size = record.static.size, map = record.static.map, levels = [];
  function at(x, y, z) { return x < 0 || y < 0 || x >= size[0] || y >= size[1] ? " " : map[z][y].charAt(x); }
  function pt(x, y, z, h) { return [x - size[0] / 2, z * GAP + h, y - size[1] / 2]; }
  function box(list, x, y, z, inset, h, top, side, dark, alpha, walls) {
    var a = x + inset, b = x + 1 - inset, c = y + inset, d = y + 1 - inset;
    list.push({pts: [pt(a, c, z, h), pt(b, c, z, h), pt(b, d, z, h), pt(a, d, z, h)], fill: top, alpha: alpha});
    if (!walls || at(x, y - 1, z) !== "#") list.push({pts: [pt(a, c, z, 0), pt(b, c, z, 0), pt(b, c, z, h), pt(a, c, z,
        h)], fill: side, alpha: alpha});
    if (!walls || at(x, y + 1, z) !== "#") list.push({pts: [pt(a, d, z, 0), pt(b, d, z, 0), pt(b, d, z, h), pt(a, d, z,
        h)], fill: side, alpha: alpha});
    if (!walls || at(x - 1, y, z) !== "#") list.push({pts: [pt(a, c, z, 0), pt(a, d, z, 0), pt(a, d, z, h), pt(a, c, z,
        h)], fill: dark, alpha: alpha});
    if (!walls || at(x + 1, y, z) !== "#") list.push({pts: [pt(b, c, z, 0), pt(b, d, z, 0), pt(b, d, z, h), pt(b, c, z,
        h)], fill: dark, alpha: alpha});
  }
  for (var z = 0; z < size[2]; z++) {
    var level = {floor: {pts: [pt(0, 0, z, 0), pt(size[0], 0, z, 0), pt(size[0], size[1], z, 0), pt(0, size[1], z, 0)],
        fill: "#222b36", alpha: 0.88},
                 tiles: [], solids: [], lines: []};
    for (var y = 0; y < size[1]; y++) {
      for (var x = 0; x < size[0]; x++) {
        var mark = at(x, y, z);
        if (mark === "#") { box(level.solids, x, y, z, 0, 1, "#56657a", "#3c4859", "#313b4a", 0.92, true); continue; }
        if (TILES[mark]) level.tiles.push({pts: [pt(x + 0.08, y + 0.08, z, 0.01), pt(x + 0.92, y + 0.08, z, 0.01),
            pt(x + 0.92, y + 0.92, z, 0.01), pt(x + 0.08, y + 0.92, z, 0.01)], fill: TILES[mark], alpha: 0.9});
        if (mark === "c") box(level.solids, x, y, z, 0.2, 0.45, "#8fa66f", "#6f8456", "#5d7048", 1, false);
        if (mark === "S") box(level.solids, x, y, z, 0.3, 0.9, "#7fb2ff", "#4f86d9", "#3f6fb5", 0.95, false);
        if (mark === "H") box(level.solids, x, y, z, 0.15, 0.8, "#b98a5c", "#94693f", "#7a5a3a", 0.8, false);
        if (mark === "u" || mark === "b") level.lines.push({a: pt(x + 0.5, y + 0.5, z, 0), b: pt(x + 0.5, y + 0.5,
            z + 1, 0), color: "#b9aef0", width: 3, alpha: 0.75});
      }
    }
    levels.push(level);
  }
  return {size: size, levels: levels, gap: GAP};
}

function spot(scene, pos, h) { return [pos[0] + 0.5 - scene.size[0] / 2, pos[2] * scene.gap + h,
    pos[1] + 0.5 - scene.size[1] / 2]; }
function mix(a, b, t) { return [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t]; }

// What changes from frame to frame, per level: {sprites: [...], lines: [...], solids: [...]}.
// ``t`` in 0..1 slides the seats from the frame before to this one.
function dynamic(scene, record, index, t) {
  var frame = record.frames[index], before = record.frames[Math.max(0, index - 1)], out = [];
  for (var z = 0; z < scene.size[2]; z++) out.push({sprites: [], lines: [], solids: []});
  function layer(pos) { return out[Math.max(0, Math.min(scene.size[2] - 1, Math.round(pos[2])))]; }
  frame.coins.forEach(function (pile) {
    layer(pile).sprites.push({p: spot(scene, pile, 0.2), r: 0.1 + 0.02 * Math.min(8, pile[3]), fill: "#ffd84a",
        stroke: "#8a6d00", text: ""});
  });
  frame.weapons.forEach(function (pile) {
    layer(pile).sprites.push({p: spot(scene, pile, 0.25), r: 0.2, fill: "#d46bff", stroke: "#4b1a66",
        text: pile[3].charAt(0).toUpperCase(), square: true});
  });
  if (frame.exit) {
    var e = frame.exit.pos, s = scene.size, x = e[0] - s[0] / 2, y = e[2] * scene.gap, zz = e[1] - s[1] / 2;
    var pulse = 0.35 + 0.15 * Math.sin(index * 1.3);
    [[x, zz, x + 1, zz], [x + 1, zz, x + 1, zz + 1], [x + 1, zz + 1, x, zz + 1], [x, zz + 1, x,
        zz]].forEach(function (q) {
      layer(e).solids.push({pts: [[q[0], y, q[1]], [q[2], y, q[3]], [q[2], y + 2.2, q[3]], [q[0], y + 2.2, q[1]]],
          fill: "#3dff8f", alpha: pulse});
    });
    layer(e).sprites.push({p: spot(scene, e, 2.5), r: 0.3, fill: "#3dff8f", stroke: "#0b5c2e", text: "EXIT"});
  }
  frame.seats.forEach(function (seat, i) {
    var was = before.seats[i], here = mix(spot(scene, was.pos, 0.55), spot(scene, seat.pos, 0.55), index ? t : 1);
    var where = t < 0.5 && index ? was.pos : seat.pos;
    if (seat.status === "out" && was.status === "out") return;
    var sprite = {p: here, r: 0.36, fill: COLORS[i % COLORS.length], stroke: "#0b0d10", text: String(i), seat: i,
                  alpha: seat.hidden ? 0.4 : 1, hp: seat.hp / 100, armour: seat.armour / 100};
    if (seat.status === "dead") { sprite.fill = "#555d68"; sprite.text = "x"; sprite.hp = 0; sprite.armour = 0;
        sprite.p = spot(scene, seat.pos, 0.2); sprite.r = 0.3; }
    layer(where).sprites.push(sprite);
  });
  frame.shots.forEach(function (shot) {
    layer(shot.from).lines.push({a: spot(scene, shot.from, 0.6), b: spot(scene, shot.to, 0.6),
        color: shot.hit ? "#ff4d4d" : "#cfd6de",
                                 width: shot.hit ? 3 : 1.5, alpha: 0.95, dash: !shot.hit});
  });
  return out;
}

// A camera orbiting ``target``: returns project(point) -> [screen x, screen y, depth, scale] or null.
function camera(yaw, pitch, distance, target, width, height) {
  var cp = Math.cos(pitch), sp = Math.sin(pitch);
  var eye = [target[0] + distance * cp * Math.sin(yaw), target[1] + distance * sp,
      target[2] + distance * cp * Math.cos(yaw)];
  var f = [target[0] - eye[0], target[1] - eye[1], target[2] - eye[2]];
  var fl = Math.sqrt(f[0] * f[0] + f[1] * f[1] + f[2] * f[2]);
  f = [f[0] / fl, f[1] / fl, f[2] / fl];
  var r = [-f[2], 0, f[0]], rl = Math.sqrt(r[0] * r[0] + r[2] * r[2]) || 1;
  r = [r[0] / rl, 0, r[2] / rl];
  var u = [r[1] * f[2] - r[2] * f[1], r[2] * f[0] - r[0] * f[2], r[0] * f[1] - r[1] * f[0]];
  var focal = 0.9 * Math.min(width, height);
  return function (p) {
    var d = [p[0] - eye[0], p[1] - eye[1], p[2] - eye[2]];
    var depth = d[0] * f[0] + d[1] * f[1] + d[2] * f[2];
    if (depth < 0.3) return null;
    var k = focal / depth;
    return [width / 2 + (d[0] * r[0] + d[2] * r[2]) * k, height / 2 - (d[0] * u[0] + d[1] * u[1] + d[2] * u[2]) * k,
        depth, k];
  };
}

// Everything to paint, back to front, in screen coordinates. Levels go bottom to top (the camera
// stays above the floors); inside a level: slab, tiles, then solids, lines and sprites by depth.
function drawList(scene, items, project, only) {
  var list = [];
  function poly(face) {
    var pts = [], depth = 0;
    for (var i = 0; i < face.pts.length; i++) {
      var q = project(face.pts[i]);
      if (!q) return null;
      pts.push([q[0], q[1]]);
      depth += q[2];
    }
    return {type: "poly", pts: pts, fill: face.fill, alpha: face.alpha, depth: depth / pts.length};
  }
  for (var z = 0; z < scene.levels.length; z++) {
    if (only >= 0 && only !== z) continue;
    var level = scene.levels[z], extra = items[z], sorted = [], flat = poly(level.floor);
    if (flat) list.push(flat);
    level.tiles.forEach(function (tile) { var p = poly(tile); if (p) list.push(p); });
    level.solids.concat(extra.solids).forEach(function (face) { var p = poly(face); if (p) sorted.push(p); });
    level.lines.concat(extra.lines).forEach(function (line) {
      if (only >= 0 && line.b[1] > (z + 0.5) * scene.gap) return;
      var a = project(line.a), b = project(line.b);
      if (a && b) sorted.push({type: "line", a: [a[0], a[1]], b: [b[0], b[1]], color: line.color, width: line.width,
          alpha: line.alpha, dash: !!line.dash, depth: Math.min(a[2], b[2]) - 0.3});
    });
    extra.sprites.forEach(function (sprite) {
      var q = project(sprite.p);
      if (q) sorted.push({type: "sprite", x: q[0], y: q[1], r: Math.max(2, sprite.r * q[3]), fill: sprite.fill,
          stroke: sprite.stroke, text: sprite.text,
                          alpha: sprite.alpha === undefined ? 1 : sprite.alpha, square: !!sprite.square, hp: sprite.hp,
                              armour: sprite.armour, seat: sprite.seat, depth: q[2] - 0.4});
    });
    sorted.sort(function (a, b) { return b.depth - a.depth; });
    for (var i = 0; i < sorted.length; i++) list.push(sorted[i]);
  }
  return list;
}

function eventLine(record, index) {
  var parts = [];
  record.events.forEach(function (event) {
    if (event.frame !== index) return;
    parts.push(event.private === undefined ? event.text : "[seat " + event.private + "] " + event.text);
  });
  return parts.join("  \u00b7  ");
}

function paint(ctx, list, width, height) {
  ctx.globalAlpha = 1;
  ctx.fillStyle = "#10141a";
  ctx.fillRect(0, 0, width, height);
  for (var i = 0; i < list.length; i++) {
    var item = list[i];
    ctx.globalAlpha = item.alpha === undefined ? 1 : item.alpha;
    if (item.type === "poly") {
      ctx.beginPath();
      ctx.moveTo(item.pts[0][0], item.pts[0][1]);
      for (var k = 1; k < item.pts.length; k++) ctx.lineTo(item.pts[k][0], item.pts[k][1]);
      ctx.closePath();
      ctx.fillStyle = item.fill;
      ctx.fill();
    } else if (item.type === "line") {
      ctx.beginPath();
      ctx.setLineDash(item.dash ? [6, 5] : []);
      ctx.moveTo(item.a[0], item.a[1]);
      ctx.lineTo(item.b[0], item.b[1]);
      ctx.strokeStyle = item.color;
      ctx.lineWidth = item.width;
      ctx.stroke();
      ctx.setLineDash([]);
    } else {
      ctx.beginPath();
      if (item.square) ctx.rect(item.x - item.r, item.y - item.r, 2 * item.r, 2 * item.r);
      else ctx.arc(item.x, item.y, item.r, 0, 2 * Math.PI);
      ctx.fillStyle = item.fill;
      ctx.fill();
      ctx.lineWidth = 1.5;
      ctx.strokeStyle = item.stroke;
      ctx.stroke();
      if (item.text && item.r > 5) {
        ctx.fillStyle = "#0b0d10";
        ctx.font = "bold " + Math.round(Math.max(9,
            item.r * (item.text.length > 1 ? 0.7 : 1.1))) + "px system-ui, sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(item.text, item.x, item.y);
      }
      if (item.hp !== undefined && item.hp > 0) {
        var w = item.r * 2.4, top = item.y - item.r - 8;
        ctx.globalAlpha = 1;
        ctx.fillStyle = "#2b3542";
        ctx.fillRect(item.x - w / 2, top, w, 4);
        ctx.fillStyle = "#6fcf6f";
        ctx.fillRect(item.x - w / 2, top, w * Math.min(1, item.hp), 4);
        if (item.armour > 0) { ctx.fillStyle = "#7fb2ff"; ctx.fillRect(item.x - w / 2, top - 3, w * Math.min(1,
            item.armour), 2); }
      }
    }
  }
  ctx.globalAlpha = 1;
}

function start() {
  var record = JSON.parse(document.getElementById("record").textContent);
  var scene = makeScene(record), canvas = document.getElementById("scene"), ctx = canvas.getContext("2d");
  var last = record.frames.length - 1, index = 0, slide = 1, playing = false, since = 0, only = -1, dirty = true;
  var yaw = 0.7, pitch = 0.75, distance = 1.5 * Math.max(scene.size[0], scene.size[1]) + 4;
  var target = [0, (scene.size[2] - 1) * scene.gap / 2, 0], width = 0, height = 0;
  var scrub = document.getElementById("scrub"), count = document.getElementById("count"),
      play = document.getElementById("play");
  var levels = document.getElementById("levels"), speed = document.getElementById("speed");
  scrub.max = String(last);
  ["all levels"].concat(scene.levels.map(function (_, z) { return "level " + z; })).forEach(function (name, i) {
    var option = document.createElement("option");
    option.value = String(i - 1);
    option.textContent = name;
    levels.appendChild(option);
  });

  function side() {
    var frame = record.frames[index], box = document.getElementById("seats");
    box.textContent = "";
    frame.seats.forEach(function (seat, i) {
      var card = document.createElement("div"), name = document.createElement("b"),
          bar = document.createElement("div"), fill = document.createElement("i"), line = document.createElement("div");
      card.className = "seat" + (seat.status === "in" ? "" : " gone");
      card.style.borderLeftColor = COLORS[i % COLORS.length];
      name.textContent = i + " \u00b7 " + (record.labels[i] || "seat " + i);
      bar.className = "bar";
      fill.style.width = Math.max(0, Math.min(100, seat.hp)) + "%";
      bar.appendChild(fill);
      line.textContent = (seat.status === "in" ? (seat.hidden ? "hidden" : "in") : seat.status) +
        " \u00b7 hp " + seat.hp + (seat.armour ? "+" + seat.armour : "") +
        " \u00b7 " + seat.coins + " coins \u00b7 " + (seat.weapon || "unarmed");
      card.appendChild(name); card.appendChild(bar); card.appendChild(line);
      box.appendChild(card);
    });
    var outcome = document.getElementById("outcome");
    outcome.textContent = index === last &&
        record.result ? "Scores: " + record.result.scores.join(", ") + " (" + record.result.reason + ")" : "";
    count.textContent = "frame " + index + " / " + last + " \u00b7 round " + record.frames[index].round;
    scrub.value = String(index);
    document.getElementById("events").textContent = eventLine(record, index) || "\u00a0";
  }
  function seek(to) { index = Math.max(0, Math.min(last, to)); slide = 1; dirty = true; side(); }
  function resize() {
    var ratio = window.devicePixelRatio || 1, box = canvas.getBoundingClientRect();
    width = Math.max(50, box.width); height = Math.max(50, box.height);
    canvas.width = Math.round(width * ratio); canvas.height = Math.round(height * ratio);
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    dirty = true;
  }
  function tick(now) {
    if (playing) {
      var step = Number(speed.value);
      if (!since) since = now;
      slide = Math.min(1, (now - since) / step);
      if (slide >= 1) {
        if (index >= last) { playing = false; play.textContent = "Play"; }
        else { index += 1; since = now; slide = 0; side(); }
      }
      dirty = true;
    }
    if (dirty) {
      dirty = false;
      if (only >= 0) target[1] = only * scene.gap; else target[1] = (scene.size[2] - 1) * scene.gap / 2;
      paint(ctx, drawList(scene, dynamic(scene, record, index, slide), camera(yaw, pitch, distance, target, width,
          height), only), width, height);
    }
    window.requestAnimationFrame(tick);
  }
  play.addEventListener("click", function () {
    playing = !playing;
    if (playing && index >= last) seek(0);
    since = 0;
    play.textContent = playing ? "Pause" : "Play";
  });
  document.getElementById("back").addEventListener("click", function () { playing = false; play.textContent = "Play";
      seek(index - 1); });
  document.getElementById("next").addEventListener("click", function () { playing = false; play.textContent = "Play";
      seek(index + 1); });
  scrub.addEventListener("input", function () { playing = false; play.textContent = "Play"; seek(Number(scrub.value));
      });
  levels.addEventListener("change", function () { only = Number(levels.value); dirty = true; });
  var held = null;
  canvas.addEventListener("pointerdown", function (e) { held = [e.clientX, e.clientY];
      canvas.setPointerCapture(e.pointerId); });
  canvas.addEventListener("pointerup", function () { held = null; });
  canvas.addEventListener("pointermove", function (e) {
    if (!held) return;
    yaw -= (e.clientX - held[0]) * 0.008;
    pitch = Math.max(0.12, Math.min(1.5, pitch + (e.clientY - held[1]) * 0.006));
    held = [e.clientX, e.clientY];
    dirty = true;
  });
  canvas.addEventListener("wheel", function (e) {
    e.preventDefault();
    distance = Math.max(6, Math.min(90, distance * (e.deltaY > 0 ? 1.1 : 0.9)));
    dirty = true;
  }, {passive: false});
  window.addEventListener("keydown", function (e) {
    if (e.key === "ArrowRight") seek(index + 1);
    else if (e.key === "ArrowLeft") seek(index - 1);
    else if (e.key === " ") { e.preventDefault(); play.click(); }
  });
  window.addEventListener("resize", resize);
  resize();
  side();
  window.requestAnimationFrame(tick);
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {makeScene: makeScene, dynamic: dynamic, camera: camera, drawList: drawList, eventLine: eventLine};
}
if (typeof document !== "undefined") start();
})();
"""
