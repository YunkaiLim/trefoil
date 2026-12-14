"""Static, sanitized stop messages and a fake external queue."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from trefoil.failures import classify
from trefoil.quota import parse_reset_hint
from trefoil.wiring import quota_hold_until

from test_wiring import LoggingPueue, wired, write_config

FIXTURES = Path(__file__).parent / "fixtures" / "quota"
ENDED = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("name,delta", [
    ("agy_out_of_quota", timedelta(hours=4, minutes=2, seconds=47)),
    ("agy_wsl_err", timedelta(hours=139, minutes=10, seconds=18)),
    ("claude_5h_limit", timedelta(hours=4, minutes=20)),
])
def test_vendor_log_to_persisted_hold(root, clock, name, delta):
    clock.now = ENDED
    config = write_config(root, lanes="[lanes.codex]\ncooldown_minutes = 5")
    queue = LoggingPueue(clock)
    queue.add(1, "Running", started=clock())
    gov = wired(root, clock, queue, config)
    gov.tick("run")
    queue.logs[1] = (FIXTURES / f"{name}.txt").read_text(encoding="utf-8")
    queue.finish(1, {"Failed": 1})
    clock.advance(minutes=3)
    [outcome] = gov.tick("run").outcomes
    assert outcome.hold_lane_until == ENDED + delta
    restarted = wired(root, clock, queue, config)
    restarted.tick("run")
    assert restarted.lane_holds["codex"][0] == ENDED + delta


@pytest.mark.parametrize("phrase,expected", [
    ("resets in 37 minutes", "2026-12-14T00:37:00Z"),
    ("resets 12:00 am (Asia/Singapore)", "2026-12-14T16:00:00Z"),
    ("resets 8:30 AM (America/New_York)", "2026-12-14T13:30:00Z"),
    ("resets at 7:23 pm (Asia/Kathmandu)", "2026-12-14T13:38:00Z"),
    ("try again at 2026-12-15T01:02:03.123+08:00", "2026-12-14T17:02:03.123Z"),
    ("until 2026-12-20 14:42", "2026-12-20T14:42:00Z"),
    ("Resets in 999999999999h", "2026-12-22T00:00:00Z"),
    ("try again at 2027-01-01T00:00:00Z", "2026-12-22T00:00:00Z"),
])
def test_quota_hint_as_utc(phrase, expected):
    stop = classify(1, f"Quota exceeded. {phrase}.")
    reset = parse_reset_hint(stop.reset_hint, ENDED)
    assert reset == datetime.fromisoformat(expected)
    assert reset.tzinfo is timezone.utc


@pytest.mark.parametrize("hint", ["", "resets in 0m", "resets in 4hxyz", "until 2026-12-11 10:30",
                                  "resets 12:20pm (Unknown/Zone)", "resets 13:00am (UTC)", "try again at 2026-02-30 10:00"])
def test_bad_or_stale_hint_preserves_policy(root, hint):
    config = write_config(root, lanes="[lanes.codex]\ncooldown_minutes = 7")
    assert quota_hold_until(config, "codex", ENDED, hint) == ENDED + timedelta(minutes=7)
    assert quota_hold_until(config, "missing", ENDED, hint) == ENDED + timedelta(minutes=15)


def test_hint_precedes_configured_window(root):
    config = write_config(root, lanes='[lanes.codex.quota]\nwindow_minutes = 60\n'
                          'anchor = "2026-12-14T00:00:00Z"\nbudget_minutes = 50')
    assert quota_hold_until(config, "codex", ENDED, "resets in 37 minutes") == ENDED + timedelta(minutes=37)
    assert quota_hold_until(config, "codex", ENDED, "resets later") == ENDED + timedelta(hours=1)
