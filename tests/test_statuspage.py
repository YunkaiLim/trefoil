"""The status page renderer and the hardware history, without the CLI.

Imports nothing from ``conftest`` and nothing that needs psutil."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from trefoil import statuspage
from trefoil.config import config_from_dict
from trefoil.executors.pueue import GroupState
from trefoil.hardware import FakeBackend, GpuReading, HardwareReading
from trefoil.hardware.history import HardwareHistory, RecordingBackend, Sample, load_samples

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


def page_for(tmp_path, samples=(), report_data=None, rows=(), groups=None, hours=6.0, tables=None, **extra):
    config = config_from_dict(tables or {"lanes": {"codex": {"max_parallel": 2}},
                                         "hardware": {"thresholds": {"cpu_percent": 0, "cpu_avg_percent_max": 80,
                                                                     "ram_free_mb_min": 4096,
                                                                     "gpu_vram_used_mb_max": 6000}}}, tmp_path)
    page = statuspage.build_page(
        config, now=NOW, rows=rows, groups=groups if groups is not None else {"agents": "codex"},
        queue_groups={"agents": GroupState("Running", 2)}, report_data=report_data or {}, samples=list(samples),
        hours=hours, full_power="off", tz=timezone.utc, **extra,
    )
    return page, statuspage.render_html(page)


def sample(minutes_ago, cpu=10.0, ram_free=8192.0, vram=None, total=16384.0):
    return Sample(at=NOW - timedelta(minutes=minutes_ago), cpu_percent=cpu, cpu_avg_percent=None, ram_free_mb=ram_free,
                  ram_total_mb=32768.0, vram_used_mb=vram, vram_total_mb=total if vram is not None else None,
                  gpu_count=1 if vram is not None else 0)


# -- rendering ------------------------------------------------------------------------------


def test_everything_from_the_log_and_the_queue_is_escaped(tmp_path):
    data = {"held": [{"id": "7", "lane": "codex", "state": "stashed", "label": "<script>alert(1)</script>",
                      "reasons": ['brief says "go" & <b>now</b>']}]}
    _, text = page_for(tmp_path, report_data=data, notes=["a <note>"])
    assert "<script>" not in text and "&lt;script&gt;alert(1)&lt;/script&gt;" in text
    assert "brief says &quot;go&quot; &amp; &lt;b&gt;now&lt;/b&gt;" in text
    assert "Note: a &lt;note&gt;" in text


def test_a_reading_past_the_limit_is_said_in_words(tmp_path):
    samples = [sample(30, cpu=50, ram_free=9000), sample(1, cpu=93, ram_free=3000)]
    _, text = page_for(tmp_path, samples=samples)
    assert "CPU, averaged: 93 % now, limit 80 % (past the limit)" in text
    assert "Free RAM: 2.9 GB now, minimum free 4.0 GB (past the limit)" in text
    assert "No GPU readings in this window." in text and text.count("<svg ") == 2


def test_folding_keeps_the_worst_reading_of_each_bucket(tmp_path):
    start = NOW - timedelta(hours=1)
    points = [(start + timedelta(seconds=10), 5.0), (start + timedelta(seconds=20), 9.0), (start + timedelta(seconds=40), 1.0)]
    assert statuspage._fold(points, start, 60.0, True) == ((start + timedelta(seconds=20), 9.0),)
    assert statuspage._fold(points, start, 60.0, False) == ((start + timedelta(seconds=40), 1.0),)
    assert statuspage._fold(points, start, 0.0, True) == tuple(points)


def test_many_readings_are_folded_to_at_most_max_points(tmp_path):
    samples = [sample(minutes / 4, cpu=minutes % 100) for minutes in range(6 * 60 * 4)]  # one every 15 s
    page, text = page_for(tmp_path, samples=samples)
    assert len(page.samples) == 6 * 60 * 4
    assert "folded into 1.5-minute buckets" in text
    cpu_svg = text[text.index("<svg "):text.index("</svg>")]
    assert cpu_svg.count('class="hit"') <= statuspage.MAX_POINTS


def test_a_stop_in_the_readings_is_a_gap_not_a_slope():
    points = [(NOW - timedelta(minutes=m), 1.0) for m in (60, 59, 58, 20, 19)]
    runs = statuspage._runs(points)
    assert [len(run) for run in runs] == [3, 2]


def test_readings_outside_the_window_are_left_out(tmp_path):
    page, text = page_for(tmp_path, samples=[sample(400), sample(10, vram=2048.0)], hours=6)
    assert [s.at for s in page.samples] == [NOW - timedelta(minutes=10)]
    assert "1 reading." in text and "Used VRAM, busiest GPU: 2.0 GB now" in text


def test_lanes_show_caps_counts_and_scaled_caps_from_the_log(tmp_path):
    rows = [{"at": "2026-01-05T11:00:00+00:00", "mode": "run", "event": "scale", "lane": "codex", "cap": 1, "why": "RAM"},
            {"at": "2026-01-05T11:30:00+00:00", "mode": "run", "event": "scale", "lane": "codex", "cap": 2, "why": "back"},
            {"at": "2026-01-05T11:40:00+00:00", "mode": "run", "task": 4, "decision": "hold"}]
    data = {"lanes": {"codex": {"running": 1, "paused": 0, "held": 2, "stashed": 3, "queued": 0}}}
    page, text = page_for(tmp_path, rows=rows, report_data=data, lane_holds={"codex": NOW + timedelta(minutes=30)})
    (lane,) = page.lanes
    assert (lane.max_parallel, lane.scaled_cap, lane.scaled_why) == (2, 2, "back")
    assert page.last_record == datetime(2026, 1, 5, 11, 40, tzinfo=timezone.utc) and page.last_record_mode == "run"
    assert "cap 2, scaled to 2" in text and "<span>3</span><small>stashed</small>" in text
    assert "New starts held until 2026-01-05 12:30." in text
    assert "lane codex holds new starts until 2026-01-05 12:30" in text


def test_a_lane_hold_in_the_past_is_not_shown(tmp_path):
    page, text = page_for(tmp_path, lane_holds={"codex": NOW - timedelta(minutes=1)})
    assert page.lanes[0].hold_until is None and "No dated effort caps and no lane holds." in text


def test_times_follow_the_given_zone(tmp_path):
    config = config_from_dict({}, tmp_path)
    zone = timezone(timedelta(hours=8))
    page = statuspage.build_page(config, now=NOW, rows=[], groups={}, queue_groups={}, report_data={}, samples=[],
                                 hours=6, full_power="off", tz=zone)
    text = statuspage.render_html(page)
    assert "Made 2026-01-05 20:00" in text and "Times are in UTC+08:00." in text


def test_quota_windows_are_listed(tmp_path):
    data = {"quota": [{"lane": "codex", "left_minutes": 60.0, "left_percent": 25.0, "budget_minutes": 240.0,
                       "used_minutes": 180.0, "resets_at": "2026-01-05T13:30:00.000+00:00", "minutes_to_reset": 90.0}]}
    _, text = page_for(tmp_path, report_data=data)
    assert '<td class="num">60 min (25%)</td>' in text and "2026-01-05 13:30 (in 1 h 30 min)" in text


# -- hardware history -----------------------------------------------------------------------------


def test_history_round_trip_keeps_the_busiest_gpu(tmp_path):
    clock_values = iter([NOW - timedelta(minutes=2), NOW - timedelta(minutes=1)])
    history = HardwareHistory(tmp_path / "hardware.jsonl", clock=lambda: next(clock_values))
    reading = HardwareReading(40.0, 24000.0, 32000.0, gpus=(GpuReading(0, "A", 1000.0, 8000.0), GpuReading(1, "B", 7000.0, 24000.0)),
                              cpu_avg_percent=35.0)
    backend = RecordingBackend(FakeBackend([reading, HardwareReading(5.0, 1000.0, 32000.0)]), history)
    assert backend.read() is reading and backend.name == "fake"
    backend.read()
    first, second = load_samples(tmp_path / "hardware.jsonl")
    assert (first.cpu, first.ram_free_mb, first.vram_used_mb, first.vram_total_mb, first.gpu_count) == (35.0, 8000.0, 7000.0, 24000.0, 2)
    assert (second.cpu, second.vram_used_mb, second.gpu_count) == (5.0, None, 0)


def test_a_failed_reading_is_not_stored(tmp_path):
    def broken():
        raise RuntimeError("no psutil")

    backend = RecordingBackend(FakeBackend(broken), HardwareHistory(tmp_path / "h.jsonl", clock=lambda: NOW))
    with pytest.raises(RuntimeError):
        backend.read()
    assert not (tmp_path / "h.jsonl").exists()


def test_the_history_is_cut_back_to_the_last_hours(tmp_path):
    path = tmp_path / "h.jsonl"
    old = [json.dumps(sample(60 * 50 + index).to_dict()) for index in range(200)]
    path.write_text("\n".join(old) + "\n", encoding="utf-8")
    history = HardwareHistory(path, clock=lambda: NOW, keep_hours=48, max_bytes=1000)
    assert history.append(HardwareReading(1.0, 1.0, 2.0))
    assert [s.at for s in load_samples(path)] == [NOW]
    assert not list(tmp_path.glob("*.tmp"))


def test_an_unwritable_history_never_raises(tmp_path):
    (tmp_path / "file").write_text("x", encoding="utf-8")
    history = HardwareHistory(tmp_path / "file" / "h.jsonl", clock=lambda: NOW)
    assert history.append(HardwareReading(1.0, 1.0, 2.0)) is False


def test_unreadable_lines_are_skipped(tmp_path):
    path = tmp_path / "h.jsonl"
    good = json.dumps(sample(5).to_dict())
    path.write_text(f'not json\n{{"at": "yesterday"}}\n[1]\n{good}\n{{"at": "2026-01-05T11:00:00"}}\n', encoding="utf-8")
    assert [s.at for s in load_samples(path)] == [NOW - timedelta(minutes=5)]
    assert load_samples(tmp_path / "missing.jsonl") == []
    assert load_samples(path, since=NOW) == []
