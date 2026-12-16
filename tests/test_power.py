import json
from datetime import datetime, timedelta, timezone

import pytest

from trefoil.effort import EffortRules
from trefoil.power import CONFIRM_PHRASE, FullPower, PowerError, parse_until

from conftest import ManualClock

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)

RULES = EffortRules.from_table({
    "lanes": {
        "cheap": {"efforts": ["low", "medium", "high"]},
        "dated": {"max_effort": "xhigh", "max_effort_until": "2026-01-12T00:00:00+00:00"},
        "capped": {"max_effort": "high"},
    }
})


@pytest.fixture
def switch(tmp_path):
    clock = ManualClock(NOW)
    power = FullPower(tmp_path / ".trefoil", RULES, clock)
    power.clock_handle = clock
    return power


def log_entries(power):
    return [json.loads(line) for line in power.log_path.read_text(encoding="utf-8").splitlines()]


def test_start_needs_the_exact_phrase(switch):
    for text in ("", "yes", "i confirm full power", "I confirm full power!", None):
        with pytest.raises(PowerError, match="exact confirmation"):
            switch.start("2h", text, who="owner")
    assert not switch.state_path.exists()
    assert not switch.active()
    assert [entry["event"] for entry in log_entries(switch)] == ["refused"] * 5


def test_start_logs_who_when_and_until(switch):
    state = switch.start("2h", f"  {CONFIRM_PHRASE}\n", who="owner")
    assert state.until == NOW + timedelta(hours=2) and state.who == "owner"
    assert switch.active()
    (entry,) = log_entries(switch)
    assert entry["event"] == "start" and entry["who"] == "owner"
    assert entry["at"] == "2026-01-05T12:00:00.000+00:00" and entry["until"] == "2026-01-05T14:00:00.000+00:00"
    assert entry["confirmation"] == CONFIRM_PHRASE


def test_it_ends_by_itself(switch):
    switch.start("90m", CONFIRM_PHRASE, who="owner")
    switch.clock_handle.advance(minutes=89)
    assert switch.active() and switch.sweep() is None
    switch.clock_handle.advance(minutes=1)
    assert not switch.active()
    ended = switch.sweep()
    assert ended is not None and ended.who == "owner"
    assert not switch.state_path.exists()
    assert log_entries(switch)[-1]["event"] == "ended"
    assert switch.sweep() is None


def test_stop_by_hand(switch):
    assert switch.stop(who="owner") is False
    switch.start("1h", CONFIRM_PHRASE, who="owner")
    assert switch.stop(who="owner") is True
    assert not switch.active()
    assert [entry["event"] for entry in log_entries(switch)] == ["start", "stop"]


def test_restart_records_the_mode_it_replaces(switch):
    switch.start("1h", CONFIRM_PHRASE, who="owner")
    switch.start("3h", CONFIRM_PHRASE, who="owner")
    assert log_entries(switch)[-1]["replaces_until"] == "2026-01-05T13:00:00.000+00:00"
    assert switch.status().until == NOW + timedelta(hours=3)


def test_effective_effort_is_the_lanes_top_allowed_tier_while_on(switch):
    off = switch.effective_effort("cheap", "medium")
    assert off.effort == "medium" and off.reasons == ("full power is off: medium as requested",)
    assert switch.effective_effort("capped", "ultra").effort == "high"  # caps apply when off too

    switch.start("2h", CONFIRM_PHRASE, who="owner")
    on = switch.effective_effort("cheap", "low")
    assert on.effort == "high"
    assert on.reasons[0].startswith("full power until 2026-01-05T14:00:00.000+00:00 (confirmed by owner")
    assert switch.effective_effort("unlisted", "low").effort == "persistent"


def test_full_power_never_lifts_an_owner_cap(switch):
    switch.start("2h", CONFIRM_PHRASE, who="owner")
    dated = switch.effective_effort("dated", "low")
    assert dated.effort == "xhigh" and "until 2026-01-12" in dated.reason
    assert switch.effective_effort("capped", "low").effort == "high"


def test_an_unreadable_state_file_counts_as_off(switch):
    switch.state_dir.mkdir(parents=True)
    switch.state_path.write_text("{not json", encoding="utf-8")
    assert switch.state() is None and not switch.active()
    switch.state_path.write_text(json.dumps({"who": "x", "started_at": "2026-01-05T12:00:00", "until": "x"}), encoding="utf-8")
    assert not switch.active()


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2h", NOW + timedelta(hours=2)),
        ("90m", NOW + timedelta(minutes=90)),
        ("1h30m", NOW + timedelta(minutes=90)),
        ("0.5h", NOW + timedelta(minutes=30)),
        ("2026-01-05T22:00:00+08:00", NOW + timedelta(hours=2)),
        (timedelta(minutes=5), NOW + timedelta(minutes=5)),
        (datetime(2026, 1, 6, tzinfo=timezone.utc), datetime(2026, 1, 6, tzinfo=timezone.utc)),
    ],
)
def test_parse_until(value, expected):
    assert parse_until(value, NOW) == expected


@pytest.mark.parametrize("value", ["", "soon", "2x", "2026-01-05T13:00:00", "0m", "2026-01-05T20:00:00+08:00", datetime(2026, 1, 6), "-1h",
                                   "99999999999999h"])
def test_parse_until_refuses_unusable_values(value):
    with pytest.raises(PowerError):
        parse_until(value, NOW)


def test_start_refuses_a_past_end(switch):
    with pytest.raises(PowerError, match="not in the future"):
        switch.start("2026-01-05T11:00:00+00:00", CONFIRM_PHRASE, who="owner")
    assert not switch.state_path.exists()
