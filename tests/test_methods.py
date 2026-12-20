import pytest

from trefoil.hardware.base import GpuReading, HardwareReading
from trefoil.methods import (
    DEFAULT_METHODS,
    Ceilings,
    MethodChoice,
    MethodsError,
    MethodTable,
    load_methods,
    load_table,
    suggest,
)


def machine(vram_total=24_000.0, vram_used=1_000.0, ram_total=64_000.0, ram_used=8_000.0, disk_free=500_000.0, gpu=True):
    gpus = (GpuReading(0, "Test GPU", vram_used, vram_total),) if gpu else ()
    return HardwareReading(cpu_percent=5.0, ram_used_mb=ram_used, ram_total_mb=ram_total, gpus=gpus,
                           gpu_note="" if gpu else "no GPU found", disk_free_mb=disk_free)


BIG = machine()
SMALL = machine(vram_total=6_000.0, vram_used=500.0, ram_total=16_000.0, ram_used=4_000.0, disk_free=20_000.0)


def names(choices):
    return [choice.method for choice in choices]


def by_name(choices):
    return {choice.method: choice for choice in choices}


def test_defaults_cover_both_kinds():
    assert names(suggest("3d", {}, BIG)) and set(names(suggest("3d", {}, BIG))) == {
        "ai-3d-service", "pro-modeling", "local-kitbash"}
    assert set(names(suggest("video", {}, BIG))) == {"code-or-engine-capture", "online-diffusion", "local-model"}
    assert set(DEFAULT_METHODS) == {"3d", "video"}


def test_every_choice_has_reasons_and_a_score_in_range():
    for kind in ("3d", "video"):
        for hardware in (BIG, SMALL, machine(gpu=False, disk_free=None)):
            for choice in suggest(kind, {"count": 4, "role": "hero"}, hardware):
                assert isinstance(choice, MethodChoice)
                assert choice.reasons and all(isinstance(reason, str) and reason for reason in choice.reasons)
                assert 0.0 <= choice.score <= 1.0
                assert (choice.score == 0.0) == (not choice.feasible)


def test_video_local_model_ruled_out_below_vram_ceiling():
    choices = by_name(suggest("video", {}, SMALL))
    local = choices["local-model"]
    assert not local.feasible and local.score == 0.0
    assert any("ruled out: needs 16384 MB VRAM, the largest GPU has 6000 MB" in reason for reason in local.reasons)
    assert choices["online-diffusion"].feasible
    ordered = suggest("video", {}, SMALL)
    assert ordered[-1].method == "local-model"  # ruled-out methods come last


def test_video_local_model_fits_a_big_machine():
    local = by_name(suggest("video", {}, BIG))["local-model"]
    assert local.feasible
    assert any(reason.startswith("VRAM ceiling fits") for reason in local.reasons)


def test_no_gpu_rules_out_gpu_methods_with_the_reason():
    choice = by_name(suggest("video", {}, machine(gpu=False)))["code-or-engine-capture"]
    assert not choice.feasible
    assert any("no GPU reading" in reason for reason in choice.reasons)


def test_low_disk_rules_out_and_unmeasured_disk_is_noted():
    low = by_name(suggest("video", {}, machine(disk_free=1_000.0)))["code-or-engine-capture"]
    assert any("ruled out: needs 10240 MB free disk, 1000 MB free" in reason for reason in low.reasons)
    unknown = by_name(suggest("video", {}, machine(disk_free=None)))["code-or-engine-capture"]
    assert unknown.feasible and any("disk not measured" in reason for reason in unknown.reasons)


def test_busy_gpu_lowers_but_does_not_rule_out():
    busy = machine(vram_total=16_000.0, vram_used=15_000.0)
    idle = machine(vram_total=16_000.0, vram_used=1_000.0)
    busy_choice = by_name(suggest("3d", {}, busy))["pro-modeling"]
    idle_choice = by_name(suggest("3d", {}, idle))["pro-modeling"]
    assert busy_choice.feasible and busy_choice.score < idle_choice.score
    assert any("would wait for running work" in reason for reason in busy_choice.reasons)


def test_hero_with_rig_prefers_pro_modeling_background_batch_prefers_kitbash():
    hero = suggest("3d", {"role": "hero", "rig": True}, BIG)
    assert hero[0].method == "pro-modeling"
    background = suggest("3d", {"role": "background", "count": 20, "parts_available": True, "deadline_hours": 24}, BIG)
    assert background[0].method == "local-kitbash"
    pro = by_name(background)["pro-modeling"]
    assert any("misses the 24 h deadline" in reason for reason in pro.reasons)


def test_kitbash_needs_parts():
    without = by_name(suggest("3d", {"parts_available": False}, BIG))["local-kitbash"]
    assert not without.feasible
    assert any("needs a library of existing parts and none is available" in reason for reason in without.reasons)
    unknown = by_name(suggest("3d", {}, BIG))["local-kitbash"]
    assert unknown.feasible and any("say whether one is available" in reason for reason in unknown.reasons)


def test_rig_needed_penalises_methods_without_rig():
    with_rig = by_name(suggest("3d", {"rig": True, "parts_available": True}, BIG))
    without = by_name(suggest("3d", {"parts_available": True}, BIG))
    assert with_rig["local-kitbash"].score < without["local-kitbash"].score
    assert any("cannot deliver the rig" in reason for reason in with_rig["local-kitbash"].reasons)


def test_style_match_moves_the_score():
    real = by_name(suggest("video", {"style": "Cinematic"}, BIG))
    plain = by_name(suggest("video", {}, BIG))
    assert real["online-diffusion"].score > plain["online-diffusion"].score
    assert real["code-or-engine-capture"].score < plain["code-or-engine-capture"].score


def test_credit_budget_rules_out_and_table_budget_applies():
    over = by_name(suggest("3d", {"count": 10, "credit_budget": 100}, BIG))["ai-3d-service"]
    assert not over.feasible
    assert any("ruled out: costs about 400 credits, over the 100 credit budget" in reason for reason in over.reasons)
    table = load_table({"credit_budget": 1000})
    fits = by_name(suggest("3d", {"count": 10}, BIG, table))["ai-3d-service"]
    assert fits.feasible and any("400 of the 1000 credit budget" in reason for reason in fits.reasons)
    free = by_name(suggest("3d", {}, BIG))["pro-modeling"]
    assert "spends no credits" in free.reasons


def test_online_methods_ignore_local_ceilings():
    choice = by_name(suggest("video", {}, machine(gpu=False, ram_total=4_000.0, ram_used=3_500.0, disk_free=10.0)))
    assert choice["online-diffusion"].feasible
    assert any("runs online" in reason for reason in choice["online-diffusion"].reasons)


def test_bad_need_lists_every_problem():
    with pytest.raises(MethodsError) as info:
        suggest("audio", {"role": "star", "count": 0, "deadline_hours": -1, "rig": "yes", "style": "", "colour": 1}, BIG)
    problems = " | ".join(info.value.problems)
    for fragment in ("kind must be one of", "unknown key 'colour'", "need.role", "need.count", "need.deadline_hours",
                     "need.rig must be true or false", "need.style"):
        assert fragment in problems
    with pytest.raises(MethodsError, match="rig applies to 3d only"):
        suggest("video", {"rig": True}, BIG)


def test_table_changes_adds_and_disables_methods():
    table = load_table({
        "3d": {
            "pro-modeling": {"enabled": False},
            "photogrammetry": {"summary": "scanning a real object", "min_vram_mb": 8000, "minutes_per_item": 90,
                               "quality": 3, "styles": ["Realistic"]},
        },
        "video": {"local-model": {"min_vram_mb": 4000}},
    })
    three_d = names(suggest("3d", {}, BIG, table))
    assert "pro-modeling" not in three_d and "photogrammetry" in three_d
    assert by_name(suggest("video", {}, SMALL, table))["local-model"].reasons[0].startswith("local-model")
    small_vram = by_name(suggest("video", {}, machine(vram_total=6_000.0, ram_total=64_000.0), table))
    assert small_vram["local-model"].feasible


def test_raw_mapping_is_accepted_as_table():
    choices = by_name(suggest("3d", {"count": 2}, BIG, {"3d": {"ai-3d-service": {"credits_per_item": 5}}}))
    assert any("costs about 10 credits" in reason for reason in choices["ai-3d-service"].reasons)


def test_bad_table_lists_every_problem():
    with pytest.raises(MethodsError) as info:
        load_table({
            "credit_budget": -5,
            "audio": {},
            "3d": {"ai-3d-service": {"quality": 7, "local": "no", "minutes_per_item": 0, "colour": "red",
                                     "styles": "all", "base": 2}},
            "video": [],
        })
    problems = info.value.problems
    assert len(problems) == 9


def test_load_methods_reads_config(tmp_path):
    (tmp_path / "trefoil.toml").write_text('[methods]\ncredit_budget = 50\n', encoding="utf-8")
    assert load_methods(tmp_path).credit_budget == 50.0
    assert load_methods(tmp_path / "none") == MethodTable()


def test_ceilings_describe():
    assert "VRAM 23000/24000 MB free" in Ceilings.of(BIG).describe()
    assert "no GPU reading (no GPU found)" in Ceilings.of(machine(gpu=False)).describe()
    assert "disk not measured" in Ceilings.of(machine(disk_free=None)).describe()
