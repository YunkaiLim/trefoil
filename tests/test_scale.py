"""Lane caps that follow free memory ([lanes.X.scale]), against the fake pueue and fake hardware."""

import json
from datetime import timedelta

import pytest

from trefoil.config import ConfigError
from trefoil.governor import HOLD, RELEASE, SCALE_FILE
from trefoil.hardware import GpuReading, HardwareReading
from trefoil.report import build_report
from trefoil.scale import LaneScale, ScaleBand, parse_scale
from trefoil.wiring import read_decision_log

from conftest import make_config
from test_governor import FakePueue, governor

BANDS = [{"ram_free_mb_below": 12288, "cap": 1}, {"ram_free_mb_at_least": 16384, "cap": 2}]
LANES = {"codex": {"max_parallel": 2, "scale": BANDS}}


class Machine:
    """A fake backend whose free RAM (and VRAM) the test sets between ticks."""

    def __init__(self, ram_free=20000.0, vram_free=None):
        self.ram_free, self.vram_free = ram_free, vram_free

    def __call__(self):
        gpus = ()
        if self.vram_free is not None:
            gpus = (GpuReading(0, "Fake GPU", 24000.0 - self.vram_free, 24000.0),)
        return HardwareReading(5.0, 32000.0 - self.ram_free, 32000.0, gpus=gpus)


@pytest.fixture
def pueue(clock):
    return FakePueue(clock, {"agents": 2})


@pytest.fixture
def machine():
    return Machine()


def scaled(root, clock, pueue, machine, lanes=LANES, **kwargs):
    gov = governor(root, clock, pueue, lanes=lanes, **kwargs)
    gov.backend._next = machine  # FakeBackend calls this for each reading
    return gov


def ticks(gov, mode, n, clock):
    results = []
    for _ in range(n):
        results.append(gov.tick(mode))
        clock.advance(seconds=30)
    return results


def scale_rows(root):
    return [row for row in read_decision_log(root / ".trefoil" / "governor.jsonl") if row.get("event") == "scale"]


# -- settings --------------------------------------------------------------------------


def test_bands_are_read_and_checked(root):
    config = make_config(root, lanes=LANES)
    lane_scale = config.lane("codex").scale
    assert lane_scale == LaneScale((ScaleBand(1, "ram_free_mb", "below", 12288.0),
                                    ScaleBand(2, "ram_free_mb", "at_least", 16384.0)), 2)
    as_table = make_config(root, lanes={"codex": {"max_parallel": 2, "scale": {"bands": BANDS}}})
    assert as_table.lane("codex").scale == lane_scale

    problems: list[str] = []
    assert parse_scale(BANDS, "[lanes.x.scale]", None, problems) is None
    assert problems == ["[lanes.x.scale] needs max_parallel on the lane: a scaled cap is never above it"]
    with pytest.raises(ConfigError) as error:
        make_config(root, lanes={"codex": {"max_parallel": 2, "scale": [
            {"ram_free_mb_below": 1000, "cap": 3},
            {"ram_free_mb_below": 1000, "vram_free_mb_below": 10, "cap": 1},
            {"ram_free_mb_at_least": 1000, "cap": 0},
            {"ram_free_mb_at_least": -1, "cap": 1},
            {"disk_free_mb_below": 5, "cap": 1},
        ]}})
    assert error.value.problems == [
        "[lanes.codex.scale] band 1 cap 3 is above the lane's max_parallel 2",
        "[lanes.codex.scale] band 2 needs exactly one of ram_free_mb_at_least, ram_free_mb_below, "
        "vram_free_mb_at_least, vram_free_mb_below",
        "[lanes.codex.scale] band 3 cap must be a whole number of 1 or more",
        "[lanes.codex.scale] band 4 ram_free_mb_at_least must be a number of MB, 0 or more",
        "[lanes.codex.scale] band 5 unknown key 'disk_free_mb_below' (use one of ram_free_mb_at_least, "
        "ram_free_mb_below, vram_free_mb_at_least, vram_free_mb_below and cap)",
        "[lanes.codex.scale] band 5 needs exactly one of ram_free_mb_at_least, ram_free_mb_below, "
        "vram_free_mb_at_least, vram_free_mb_below",
    ]
    with pytest.raises(ConfigError, match="must be a non-empty list"):
        make_config(root, lanes={"codex": {"max_parallel": 2, "scale": []}})


def test_only_below_bands_that_never_reach_max_parallel_are_refused(root):
    """Audit 2, low: with no *_at_least band the cap starts at the lowest band cap and stays there."""
    problems: list[str] = []
    assert parse_scale([{"ram_free_mb_below": 12288, "cap": 1}], "[lanes.x.scale]", 2, problems) is None
    assert problems == ["[lanes.x.scale] has only *_below bands: the cap starts at 1 and nothing ever raises it to "
                        "max_parallel 2; add a band such as { ram_free_mb_at_least = 16384, cap = 2 }"]
    with pytest.raises(ConfigError, match="only \\*_below bands"):
        make_config(root, lanes={"codex": {"max_parallel": 2, "scale": [{"ram_free_mb_below": 12288, "cap": 1},
                                                                         {"vram_free_mb_below": 2000, "cap": 1}]}})
    # a below band whose cap is max_parallel itself traps nothing, and an at_least band can raise
    assert parse_scale([{"ram_free_mb_below": 12288, "cap": 1}], "[lanes.x.scale]", 1, []) is not None
    assert parse_scale(BANDS, "[lanes.x.scale]", 2, []) is not None


def test_shadow_names_a_scaled_groups_parallel_above_max_parallel(root, clock, pueue, machine):
    """Audit 2, low: the drift note skipped every scaled lane."""
    pueue.groups["agents"]["parallel_tasks"] = 5
    result = scaled(root, clock, pueue, machine).tick("shadow")
    assert "group agents parallel is 5, lane codex cap is 2 (its [lanes.codex.scale] cap is never above that)" in (
        result.config_notes_new)
    pueue.groups["agents"]["parallel_tasks"] = 1  # below: the scaling's own business
    assert not any("parallel is" in note for note in scaled(root, clock, pueue, machine).tick("shadow").config_notes)


def test_raise_after_s_defaults_to_600_and_is_checked(root):
    assert make_config(root, lanes=LANES).lane("codex").scale.raise_after_s == 600
    quick = make_config(root, lanes={"codex": {"max_parallel": 2, "scale": {"bands": BANDS, "raise_after_s": 0}}})
    assert quick.lane("codex").scale.raise_after_s == 0
    for bad in (-1, 86401, True, "600"):
        problems: list[str] = []
        assert parse_scale({"bands": BANDS, "raise_after_s": bad}, "[lanes.x.scale]", 2, problems) is None
        assert problems == ["[lanes.x.scale] raise_after_s must be a number of seconds from 0 to 86400"]


def test_the_lowest_matching_cap_wins_and_between_bands_keeps_the_current_one():
    lane_scale = LaneScale((ScaleBand(1, "ram_free_mb", "below", 12288.0), ScaleBand(2, "ram_free_mb", "at_least", 16384.0),
                            ScaleBand(1, "vram_free_mb", "below", 4000.0)), 2)
    assert lane_scale.decide(None, {"ram_free_mb": 20000, "vram_free_mb": 9000}).cap == 2
    assert lane_scale.decide(None, {"ram_free_mb": 20000, "vram_free_mb": 3000}).cap == 1  # VRAM band is lower
    assert lane_scale.decide(2, {"ram_free_mb": 14000, "vram_free_mb": None}).band is None
    assert lane_scale.decide(2, {"ram_free_mb": 14000}).cap == 2
    assert lane_scale.decide(1, {"ram_free_mb": 14000}).cap == 1
    assert lane_scale.decide(None, {"ram_free_mb": 14000}).cap == 1  # no band yet: the lowest band cap
    assert lane_scale.decide(None, {}).cap == 1  # no reading for any band


def test_a_cap_is_never_above_max_parallel():
    lane_scale = LaneScale((ScaleBand(3, "ram_free_mb", "at_least", 0.0),), 2)  # built by hand, past the parser
    assert lane_scale.decide(None, {"ram_free_mb": 50000}).cap == 2
    assert lane_scale.decide(5, {"ram_free_mb": None}).cap == 2


# -- the governor ----------------------------------------------------------------------


def test_the_cap_goes_down_on_the_averaged_reading_and_only_stops_new_releases(root, clock, pueue, machine):
    pueue.add(1, "Running", started=clock() - timedelta(minutes=10), root=root)
    pueue.add(2, "Running", started=clock() - timedelta(minutes=10), root=root)
    pueue.add(3, root=root)
    gov = scaled(root, clock, pueue, machine)
    first = gov.tick("run")
    assert [change.describe() for change in first.scale_changes] == [
        "lane codex cap starts at 2 (max_parallel 2): averaged free RAM 20000 MB is at least 16384 MB "
        "(average of the last 1 reading)"]
    assert pueue.groups["agents"]["parallel_tasks"] == 2

    machine.ram_free = 10000
    second, third, fourth = ticks(gov, "run", 3, clock)
    assert second.scale_changes == () and third.scale_changes == ()  # averages 16667 and 13333: not below the band yet
    assert [change.cap for change in fourth.scale_changes] == [1]
    assert fourth.scale_changes[0].why == "averaged free RAM 10000 MB is below 12288 MB"  # lower fast: at once
    assert fourth.scale_changes[0].window() == "average of the last 3 readings, 60 s"
    assert "parallel agents 1" in fourth.actions_taken and pueue.groups["agents"]["parallel_tasks"] == 1
    assert [task["status"] for task in pueue.tasks.values()] == ["Running", "Running", "Stashed"]
    assert not any(call[0] in ("pause", "kill", "remove") for call in pueue.calls)

    pueue.set(2, status="Done", result="Success")
    held = gov.tick("run").decision(3)
    assert held.action == HOLD
    assert "lane codex scaled cap 1 reached (max_parallel 2; [lanes.codex.scale] follows free memory)" in held.reasons

    rows = scale_rows(root)
    assert [(row["previous"], row["cap"], row["ram_free_mb"]) for row in rows] == [(None, 2, 20000), (2, 1, 10000)]
    assert (rows[1]["average_ticks"], rows[1]["average_span_s"]) == (3, 60) and "raise_after_s" not in rows[1]


def test_the_cap_comes_back_up_and_the_parallel_is_restored(root, clock, pueue, machine):
    machine.ram_free = 8000
    pueue.add(1, "Running", started=clock() - timedelta(minutes=10), root=root)
    pueue.add(2, root=root)
    gov = scaled(root, clock, pueue, machine)
    ticks(gov, "run", 3, clock)
    assert pueue.groups["agents"]["parallel_tasks"] == 1
    machine.ram_free = 24000
    waiting = ticks(gov, "run", 22, clock)  # the average is high from the 2nd tick; 600 s later is the 22nd
    assert all(result.scale_changes == () for result in waiting[:-1]) and pueue.groups["agents"]["parallel_tasks"] == 2
    (up,) = waiting[-1].scale_changes
    assert (up.previous, up.cap, up.raise_after_s) == (1, 2, 600)
    assert up.why == "averaged free RAM 24000 MB is at least 16384 MB and has been for 600 s (raise_after_s 600)"
    assert [result.released for result in waiting if result.released] == [(2,)]


# A trace of free RAM, one sample a minute (GB): it dips, spikes to 42 GB for a few minutes and dips again.
TRACE_GB = [15.2, 6.6, 9.4, 6.2, 42.2, 26.2, 23.5, 18.8, 4.7, 7.3, 6.7, 14.0, 35.4, 27.8]


def run_trace(root, clock, pueue, machine, raise_after_s):
    lanes = {"codex": {"max_parallel": 2, "scale": {"bands": BANDS, "raise_after_s": raise_after_s}}}
    (root / ".trefoil").mkdir(exist_ok=True)
    (root / ".trefoil" / SCALE_FILE).write_text('{"run": {"codex": 2}}', encoding="utf-8")  # the lane was at 2
    gov = scaled(root, clock, pueue, machine, lanes=lanes)
    caps = []
    for gb in TRACE_GB:
        machine.ram_free = gb * 1024
        gov.tick("run")
        caps.append(pueue.groups["agents"]["parallel_tasks"])
        clock.advance(seconds=60)
    return caps


def test_on_a_real_trace_the_cap_drops_at_once_and_a_spike_does_not_raise_it(root, clock, pueue, machine):
    caps = run_trace(root, clock, pueue, machine, raise_after_s=600)
    assert caps == [2] + [1] * 13  # down at the 6.6 sample, then held: no flip back on the 42.2 spike
    rows = scale_rows(root)
    assert [(row["previous"], row["cap"], row["average_ticks"], row["average_span_s"]) for row in rows] == [(2, 1, 2, 60)]


def test_without_the_raise_delay_the_same_trace_flips_back_on_the_spike(root, clock, pueue, machine):
    caps = run_trace(root, clock, pueue, machine, raise_after_s=0)
    assert caps[:5] == [2, 1, 1, 1, 2]  # the average of 9.4, 6.2 and 42.2 GB is over 16 GB
    assert caps.count(2) > 1 and 1 in caps[5:]


def test_a_raise_that_stops_being_asked_for_starts_over(root, clock, pueue, machine):
    lanes = {"codex": {"max_parallel": 2, "scale": {"bands": BANDS, "raise_after_s": 300}}}
    gov = scaled(root, clock, pueue, machine, lanes=lanes)
    caps = []
    # one reading a minute; averages of 3: 12000, 26000 (asked for), 22000, 22667, 14000 (between bands:
    # no longer asked for), 19333 (asked for again), then 24667 and up
    for free in [12000, 40000, 14000, 14000, 14000, 30000, 30000, 30000, 30000, 30000, 30000]:
        machine.ram_free = free
        gov.tick("run")
        caps.append(pueue.groups["agents"]["parallel_tasks"])
        clock.advance(seconds=60)
    assert caps == [1] * 10 + [2]  # 300 s after the second ask, not after the first


def test_between_bands_the_cap_holds_in_both_directions(root, clock, pueue, machine):
    gov = scaled(root, clock, pueue, machine)
    ticks(gov, "run", 3, clock)
    machine.ram_free = 14000
    assert all(result.scale_changes == () for result in ticks(gov, "run", 6, clock))
    assert pueue.groups["agents"]["parallel_tasks"] == 2
    machine.ram_free = 9000
    ticks(gov, "run", 3, clock)
    assert pueue.groups["agents"]["parallel_tasks"] == 1
    machine.ram_free = 14000
    assert all(result.scale_changes == () for result in ticks(gov, "run", 6, clock))
    assert pueue.groups["agents"]["parallel_tasks"] == 1


def test_a_single_noisy_sample_changes_nothing(root, clock, pueue, machine):
    gov = scaled(root, clock, pueue, machine)
    ticks(gov, "run", 3, clock)
    machine.ram_free = 3000  # one bad sample: the average of 20000, 20000, 3000 is 14333
    noisy = gov.tick("run")
    machine.ram_free = 20000
    after = ticks(gov, "run", 3, clock)
    assert noisy.scale_changes == () and all(result.scale_changes == () for result in after)
    assert [call for call in pueue.calls if call[0] == "parallel"] == []  # it was already 2


def test_shadow_mode_changes_nothing_but_logs_and_holds(root, clock, pueue, machine):
    machine.ram_free = 8000
    pueue.add(1, "Running", started=clock() - timedelta(minutes=10), root=root)
    pueue.add(2, root=root)
    gov = scaled(root, clock, pueue, machine)
    result = gov.tick("shadow")
    assert [change.cap for change in result.scale_changes] == [1]
    assert result.decision(2).action == HOLD
    assert pueue.release_calls == [] and pueue.groups["agents"]["parallel_tasks"] == 2
    assert [row["mode"] for row in scale_rows(root)] == ["shadow"]


def test_vram_bands_use_the_gpu_with_the_least_free_vram(root, clock, pueue):
    machine = Machine(ram_free=20000, vram_free=3000)
    lanes = {"codex": {"max_parallel": 2, "scale": [{"vram_free_mb_below": 4000, "cap": 1},
                                                     {"vram_free_mb_at_least": 8000, "cap": 2}]}}
    gov = scaled(root, clock, pueue, machine, lanes=lanes)
    change = gov.tick("shadow").scale_changes[0]
    assert (change.cap, change.why) == (1, "averaged free VRAM 3000 MB is below 4000 MB")
    assert change.to_dict()["vram_free_mb"] == 3000 and "ram_free_mb" not in change.to_dict()


def test_an_owner_change_to_the_parallel_is_not_undone(root, clock, pueue, machine):
    machine.ram_free = 8000
    gov = scaled(root, clock, pueue, machine)
    ticks(gov, "run", 3, clock)
    assert pueue.groups["agents"]["parallel_tasks"] == 1
    pueue.groups["agents"]["parallel_tasks"] = 1  # unchanged: still the governor's
    pueue.groups["agents"]["parallel_tasks"] = 0  # the owner sets it to unlimited ...
    result = gov.tick("run")
    assert any("changed to unlimited outside the governor" in note for note in result.notes)
    assert pueue.groups["agents"]["parallel_tasks"] == 1  # ... which is above the cap, so it is lowered again
    machine.ram_free = 24000
    ticks(gov, "run", 3, clock)
    assert pueue.groups["agents"]["parallel_tasks"] == 1  # raise slow: not yet
    clock.advance(seconds=600)
    gov.tick("run")
    assert pueue.groups["agents"]["parallel_tasks"] == 2


def test_an_owners_lower_limit_is_not_raised(root, clock, pueue, machine):
    pueue.groups["agents"]["parallel_tasks"] = 1
    gov = scaled(root, clock, pueue, machine)
    ticks(gov, "run", 3, clock)
    assert pueue.groups["agents"]["parallel_tasks"] == 1 and [c for c in pueue.calls if c[0] == "parallel"] == []
    raising = scaled(root, clock, pueue, machine, table={"raise_parallel": True})
    raising.tick("run")
    assert pueue.groups["agents"]["parallel_tasks"] == 2


def test_the_cap_is_kept_across_a_restart_and_when_max_parallel_drops(root, clock, pueue, machine):
    machine.ram_free = 8000
    ticks(scaled(root, clock, pueue, machine), "run", 1, clock)
    assert json.loads((root / ".trefoil" / SCALE_FILE).read_text(encoding="utf-8")) == {
        "run": {"codex": 1}, "run_groups": {"agents": {"owner": 2, "set": 1}}}
    machine.ram_free = 14000  # between bands: the restarted governor keeps the saved cap
    restarted = scaled(root, clock, pueue, machine)
    assert restarted.tick("run").scale_changes == ()
    (root / ".trefoil" / SCALE_FILE).write_text('{"run": {"codex": 2}}', encoding="utf-8")
    lower = {"codex": {"max_parallel": 1, "scale": [{"ram_free_mb_below": 12288, "cap": 1}]}}
    assert [change.cap for change in scaled(root, clock, pueue, machine, lanes=lower).tick("run").scale_changes] == [1]


def test_a_restart_while_the_cap_is_lowered_raises_the_group_again(root, clock, pueue, machine):
    """Audit 2 (b): the owner's parallel from before the scaling lowered it is kept in the state
    file, so a governor restarted while the cap is 1 raises the group back once memory is back."""
    quick = {"codex": {"max_parallel": 2, "scale": {"bands": BANDS, "raise_after_s": 0}}}
    machine.ram_free = 8000
    scaled(root, clock, pueue, machine, lanes=quick).tick("run")
    assert pueue.groups["agents"]["parallel_tasks"] == 1
    clock.advance(minutes=15)
    machine.ram_free = 24000
    restarted = scaled(root, clock, pueue, machine, lanes=quick)
    result = restarted.tick("run")
    assert [change.cap for change in result.scale_changes] == [2]
    assert "parallel agents 2" in result.actions_taken and pueue.groups["agents"]["parallel_tasks"] == 2
    assert not any("outside the governor" in note for note in result.notes)


def test_a_restart_with_the_cap_still_low_waits_and_then_raises(root, clock, pueue, machine):
    machine.ram_free = 8000
    scaled(root, clock, pueue, machine).tick("run")
    restarted = scaled(root, clock, pueue, machine)
    ticks(restarted, "run", 3, clock)
    assert pueue.groups["agents"]["parallel_tasks"] == 1  # memory is still short: nothing changes
    machine.ram_free = 24000
    ticks(restarted, "run", 22, clock)  # raise slow: 600 s of asking
    assert pueue.groups["agents"]["parallel_tasks"] == 2


def test_after_a_restart_an_owner_change_still_gives_the_group_back(root, clock, pueue, machine):
    quick = {"codex": {"max_parallel": 2, "scale": {"bands": BANDS, "raise_after_s": 0}}}
    machine.ram_free = 8000
    scaled(root, clock, pueue, machine, lanes=quick).tick("run")
    pueue.groups["agents"]["parallel_tasks"] = 1  # still what the governor set ...
    pueue.groups["agents"]["parallel_tasks"] = 3  # ... until the owner sets 3 by hand while it is stopped
    machine.ram_free = 8000
    restarted = scaled(root, clock, pueue, machine, lanes=quick)
    first = restarted.tick("run")
    assert any("changed to 3 outside the governor" in note for note in first.notes)
    assert pueue.groups["agents"]["parallel_tasks"] == 1  # above the cap: lowered again, the owner's value is 3
    clock.advance(seconds=30)
    machine.ram_free = 24000
    ticks(restarted, "run", 3, clock)  # the average of the last 3 readings passes 16384 MB on the third
    assert pueue.groups["agents"]["parallel_tasks"] == 2  # back up to the cap (the owner's 3 is above it)
    state = json.loads((root / ".trefoil" / SCALE_FILE).read_text(encoding="utf-8"))
    assert state["run_groups"] == {"agents": {"owner": 3, "set": 2}}


def test_an_owners_lower_limit_is_still_not_raised_after_a_restart(root, clock, pueue, machine):
    pueue.groups["agents"]["parallel_tasks"] = 1  # the owner's, before any scaling
    machine.ram_free = 8000
    scaled(root, clock, pueue, machine).tick("run")
    machine.ram_free = 24000
    restarted = scaled(root, clock, pueue, machine, lanes={"codex": {"max_parallel": 2, "scale": {
        "bands": BANDS, "raise_after_s": 0}}})
    restarted.tick("run")
    assert pueue.groups["agents"]["parallel_tasks"] == 1
    assert [call for call in pueue.calls if call[0] == "parallel"] == []


def test_explain_and_shadow_do_not_touch_the_saved_group_record(root, clock, pueue, machine):
    machine.ram_free = 8000
    scaled(root, clock, pueue, machine).tick("run")
    path = root / ".trefoil" / SCALE_FILE
    saved = path.read_text(encoding="utf-8")
    scaled(root, clock, pueue, machine).tick("shadow")
    assert json.loads(path.read_text(encoding="utf-8"))["run_groups"] == json.loads(saved)["run_groups"]


def test_no_reading_keeps_the_cap(root, clock, pueue, machine):
    gov = scaled(root, clock, pueue, machine)
    gov.tick("run")
    gov.backend._next = lambda: 1 / 0
    result = gov.tick("run")
    assert result.scale_changes == () and any("cannot read the hardware" in error for error in result.errors)
    assert pueue.groups["agents"]["parallel_tasks"] == 2


def test_lanes_without_scale_are_untouched(root, clock, pueue):
    pueue.groups["agents"]["parallel_tasks"] = 8
    pueue.add(1, root=root)
    gov = governor(root, clock, pueue)
    result = gov.tick("run")
    assert result.scale_changes == () and result.actions_taken[0] == "parallel agents 2"
    assert result.decision(1).action == RELEASE


def test_the_report_lists_cap_changes(root, clock, pueue, machine):
    gov = scaled(root, clock, pueue, machine)
    gov.tick("run")
    machine.ram_free = 9000
    ticks(gov, "run", 3, clock)
    rows = read_decision_log(root / ".trefoil" / "governor.jsonl")
    report = build_report(rows, [], {}, [], clock())
    assert [(change["previous"], change["cap"]) for change in report.data["lane_caps"]] == [(None, 2), (2, 1)]
    assert "## Lane caps (2 changes)" in report.markdown
    assert "codex: 2 -> 1 (max_parallel 2, run): averaged free RAM" in report.markdown
