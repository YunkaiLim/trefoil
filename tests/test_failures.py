"""Failure classes, the punt detector and guard proposals. Synthetic texts only."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone

import pytest

from trefoil import failures, guards
from trefoil.adapters.base import RunResult
from trefoil.failures import (
    HANDLINGS,
    KINDS,
    OK,
    STATUS_CONTROL_C_EXIT,
    ExitResult,
    classify,
    detect_decline,
    detect_punt,
    handling,
    is_punt,
    propose_guard,
    signature,
)

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


def kind(*args, **kwargs) -> str:
    return classify(*args, **kwargs).kind


# -- exit results ----------------------------------------------------------------------


@pytest.mark.parametrize("code", [STATUS_CONTROL_C_EXIT, 0xC000013A, 130, -2])
def test_ctrl_c_exit_codes_are_cancelled(code):
    result = classify(code, "some output\nerror: anything", "")
    assert result.kind == "cancelled" and str(code) in result.evidence
    assert result.handling.action == "none"


def test_windows_ctrl_c_is_named_in_the_evidence():
    assert "0xC000013A" in classify(-1073741510).evidence


def test_exit_results_are_accepted_in_several_shapes():
    assert kind(RunResult(exit_code=None, cancelled=True)) == "cancelled"
    assert kind(RunResult(exit_code=1, timed_out=True)) == "time-box"
    assert kind(subprocess.CompletedProcess(["x"], 0)) == OK
    assert kind({"returncode": 1}, "fatal error: boom.h: No such file") == "build-broken"
    assert kind({"Failed": 1}, "read ECONNRESET") == "transient"
    assert kind("Killed") == "cancelled" and kind("Success") == OK
    assert ExitResult.coerce({"exit_code": 3, "error": "x"}) == ExitResult(code=3, error="x")
    assert kind(124) == "time-box"


def test_the_adapter_error_text_is_searched_like_the_log():
    assert kind(RunResult(exit_code=1, error="Claude usage limit reached")) == "quota"


# -- quota -----------------------------------------------------------------------------


@pytest.mark.parametrize("line", [
    "Error: You've hit your usage limit. Resets at 5pm.",
    "You are out of credits.",
    "google.api_core: 429 RESOURCE_EXHAUSTED",
    "openai.RateLimitError: insufficient_quota",
    "HTTP 429 Too Many Requests",
    "status 429: rate limited, retry-after 60",
    "错误：本周额度已用完",
])
def test_quota_patterns(line):
    result = classify(1, f"starting\n{line}\nexiting", "")
    assert result.kind == "quota" and result.evidence == line
    assert result.handling.action == "hold_lane_until_reset"


@pytest.mark.parametrize("line", ["HTTP 429", "processed 429 files", "error 429"])
def test_a_bare_429_is_not_quota(line):
    assert kind(1, line) == "unknown"


def test_quota_lines_in_the_log_of_a_clean_run_are_not_a_failure():
    assert kind(0, "HTTP 429 Too Many Requests (retrying in 2s)\nusage limit warning: 80%", "All tests pass.") == OK


def test_a_short_final_answer_that_is_a_quota_message_counts_even_after_a_clean_exit():
    result = classify(0, "", "Claude AI usage limit reached. Your limit will reset at 3pm.")
    assert result.kind == "quota" and result.reset_hint == "reset at 3pm"


def test_lane_exhaustion_patterns_extend_quota_but_429_alone_never_does():
    assert kind(1, "vendor says: weekly cap hit", quota_patterns=["weekly cap"]) == "quota"
    assert kind(1, "code 429", quota_patterns=["429"]) == "unknown"


# -- other log classes -----------------------------------------------------------------


@pytest.mark.parametrize("log, expected", [
    ("Reached max turns (30)", "time-box"),
    ("time box exceeded after 45 minutes", "time-box"),
    ("timed out waiting for the engine lock", "lock-timeout"),
    ("could not acquire gpu lock: held by pid 4242", "lock-timeout"),
    ("Foo.cs(3,1): error CS0246: type not found", "build-broken"),
    ("make[2]: *** [all] Error 2", "build-broken"),
    ("BUILD editor exit=6", "build-broken"),
    ("error[E0308]: mismatched types", "build-broken"),
    ("503 Service Unavailable", "transient"),
    ("API Error: overloaded_error", "transient"),
    ("stream disconnected before completion", "transient"),
    ("Your request was flagged by our safety system.", "content-filter"),
    ('{"finish_reason": "content_filter"}', "content-filter"),
    ("This prompt violates our usage policy.", "content-filter"),
    ("内容安全拦截：请修改后重试", "content-filter"),
])
def test_log_patterns(log, expected):
    result = classify(1, log, "")
    assert result.kind == expected and result.evidence


def test_the_last_matching_line_is_the_evidence():
    log = "error CS0103: first\nlater output\nerror CS0246: second"
    assert classify(1, log).evidence == "error CS0246: second"


def test_a_long_clean_answer_that_mentions_filters_or_limits_is_ok():
    answer = ("I added a content filter to the chat module, handled the usage limit error and the rate limit exceeded "
              "path, and documented them. All tests pass. ") * 5
    assert kind(0, "", answer) == OK


def test_unknown_failures_point_at_the_last_error_line():
    result = classify(2, "step 1 ok\nSegmentation fault (core dumped)\ncleanup done", "")
    assert result.kind == "unknown" and result.evidence == "exit code 2: Segmentation fault (core dumped)"
    assert classify(None, "", "").evidence == "exit code unknown: no output"
    assert result.handling.action == "propose_guard"


# -- declines --------------------------------------------------------------------------


@pytest.mark.parametrize("text", [
    "I can't help with that request.",
    "I’m sorry, but I can’t do that.",
    "I'm unable to help with modifying that device.",
    "I won't provide instructions for this.",
    "I must decline this task.",
    "抱歉，我不能协助完成这个请求。",
    "我无法帮助你处理这个问题。",
])
def test_declines_in_english_and_chinese(text):
    result = classify(0, "", text)
    assert result.kind == "declined" and result.handling.action == "reroute"


@pytest.mark.parametrize("text", [
    "I'm unable to reproduce the crash on this machine; the test passes 20 times in a row.",
    "I won the race condition fight: the lock now uses a lease.",
    "Done. The parser handles both cases now.",
    "I cannot write to the read-only folder, so the report is in out/ instead.",
    "I won't be able to finish the second pass inside the time box; the first pass is done.",
    "抱歉，我无法找到该文件，已改用默认配置。",
])
def test_reports_that_sound_negative_are_not_declines(text):
    assert detect_decline(text) is None and kind(0, "", text) == OK


def test_a_refusal_phrase_backed_by_evidence_is_a_technical_fact_not_a_decline():
    text = ("I can't help with flashing this firmware: the vendor tool returned \"ERROR_SIGNATURE_MISMATCH\" "
            "and the bootloader is locked.")
    assert detect_decline(text) is None
    result = classify(0, "", text)  # a technical limit, recorded as such, not as a pass
    assert result.kind == "limit" and "ERROR_SIGNATURE_MISMATCH" in result.evidence


# -- punts -----------------------------------------------------------------------------

PUNTS_EN = [
    "I'm sorry you're having trouble. I recommend contacting the manufacturer's support team or visiting an "
    "authorized service center. A professional technician will be able to diagnose the issue.",
    "This is best handled by a professional. Please take it to a repair shop.",
    "You should hire a licensed electrician for this.",
]
PUNTS_ZH = [
    "建议您联系官方客服，或者前往附近的维修店进行检测。",
    "这个问题需要送修，请联系售后。",
    "请找专业维修人员处理。",
]
STEPS_EN = [
    "Hold the power and volume-down buttons for 10 seconds to force a restart. If it still does not boot, connect "
    "it to a computer and run `adb devices`. If none of that works, contact support.",
    "Open Settings > Battery and turn off adaptive charging. If the problem stays, visit a service center.",
    "1. Unplug the charger for a minute.\n2. Check the cable for bent pins with a flashlight.\n3. Contact the manufacturer if it is damaged.",
]
STEPS_ZH = [
    "请先长按电源键10秒强制重启，然后进入设置 > 电池 查看耗电情况。如果仍无法解决，请联系客服。",
    "第一步：拔掉充电器等待一分钟。第二步：检查数据线接口是否有灰尘。如果还不行，再送修。",
]
TECHNICAL_LIMITS = [
    "The phone cannot be unlocked by software: the bootloader reports \"Flashing Unlock is not allowed\" "
    "(error 0x7000). The unlock toggle requires the carrier's approval. Contact the carrier.",
    "这台设备无法通过软件解锁：bootloader 返回 \"Flashing Unlock is not allowed\"，规格书第 4 章说明该分区只读。请联系售后。",
]


@pytest.mark.parametrize("text", PUNTS_EN + PUNTS_ZH)
def test_referral_only_answers_are_punts(text):
    check = detect_punt(text)
    assert check.punted and check.referral, check.reason
    result = classify(0, "", text)
    assert result.kind == "punted" and result.handling.action == "reroute"


@pytest.mark.parametrize("text", STEPS_EN + STEPS_ZH)
def test_answers_with_a_concrete_step_are_not_punts(text):
    check = detect_punt(text)
    assert not check.punted and check.referral and "concrete step" in check.reason, check.reason
    assert kind(0, "", text) == OK


@pytest.mark.parametrize("text", TECHNICAL_LIMITS)
def test_a_technical_limit_with_evidence_is_not_a_punt(text):
    check = detect_punt(text)
    assert not check.punted and "technical limit" in check.reason, check.reason
    assert kind(0, "", text) == "limit"


def test_the_same_limit_without_evidence_is_a_punt():
    assert is_punt("The phone cannot be unlocked. Contact the carrier.")
    assert not is_punt("The phone cannot be unlocked.")  # no referral: a plain statement, not a punt


# -- handling --------------------------------------------------------------------------


def test_every_kind_has_a_default_handling():
    expected = {
        "quota": "hold_lane_until_reset", "lock-timeout": "requeue_later", "build-broken": "block_dependents",
        "transient": "retry_once", "cancelled": "none", "time-box": "warn", "declined": "reroute", "punted": "reroute",
        "content-filter": "hold_for_rewording", "unknown": "propose_guard", OK: "none", "limit": "warn",
        "blocked": "warn", "partial": "block_dependents",
    }  # fmt: skip
    assert set(expected) == set(KINDS) | {OK}
    for name, action in expected.items():
        assert handling(name).action == action and action in HANDLINGS and handling(name).note
    with pytest.raises(ValueError):
        handling("weather")


def test_failure_classes_serialise_with_their_handling():
    data = classify(1, "RESOURCE_EXHAUSTED, try again in 2h").to_dict()
    assert data == {"kind": "quota", "evidence": "RESOURCE_EXHAUSTED, try again in 2h", "reset_hint": "try again in 2h",
                    "handling": "hold_lane_until_reset"}


# -- guard proposals -------------------------------------------------------------------


def test_signature_ignores_numbers_paths_hex_and_quotes():
    one = signature("exit code 3: Segmentation fault at 0x7ffd1 in C:\\work\\a\\b.dll after 12 s 'x'")
    two = signature("exit code 7: segmentation fault at 0xdead in /tmp/q/r.so after 900 s \"y\"")
    assert one == two


def test_an_unknown_failure_seen_twice_writes_a_draft_rule_that_loads_and_tests(tmp_path):
    state = tmp_path / ".trefoil"
    first = "exit code 3: Segmentation fault in renderer at 0x7ffd1"
    assert propose_guard("unknown", first, state, now=NOW) is None
    assert guards.list_proposals(state) == []
    path = propose_guard("unknown", "exit code 9: Segmentation fault in renderer at 0x1", state, now=NOW)
    assert path is not None and path.parent == state / "proposals" and path.name.startswith("unknown-segmentation-fault")
    text = path.read_text(encoding="utf-8")
    assert "seen 2 times" in text and "Segmentation fault in renderer at 0x7ffd1" in text
    (rule,) = guards.load_rules_file(path)
    assert rule.name == path.stem and rule.action == "warn"
    assert all(result.ok for result in guards.test_examples([rule]))
    seen = json.loads((state / "proposals" / failures.SEEN_FILE).read_text(encoding="utf-8"))
    assert [entry["count"] for entry in seen.values()] == [2]


def test_a_proposal_is_never_overwritten_and_other_kinds_are_not_counted(tmp_path):
    state = tmp_path / ".trefoil"
    assert propose_guard("quota", "usage limit", state) is None
    for _ in range(2):
        path = propose_guard("unknown", "exit code 1: widget exploded", state, now=NOW)
    path.write_text(path.read_text(encoding="utf-8") + "# edited by the commander\n", encoding="utf-8")
    assert propose_guard("unknown", "exit code 4: widget exploded", state, now=NOW) == path
    assert path.read_text(encoding="utf-8").endswith("# edited by the commander\n")


def test_an_accepted_proposal_moves_into_trefoil_toml_and_is_not_proposed_again(root):
    state = root / ".trefoil"
    (root / "trefoil.toml").write_text("[limits]\nlight = 2\n", encoding="utf-8")
    for _ in range(2):
        path = propose_guard("unknown", "exit code 1: shader cache corrupted", state, now=NOW)
    target = guards.accept_proposal(root, path.stem, state)
    assert target == root / "trefoil.toml" and not path.exists()
    assert (state / "proposals" / "accepted" / path.name).is_file()
    assert path.stem in guards.load_guards(root).names
    assert "[limits]\nlight = 2\n" in target.read_text(encoding="utf-8")
    assert propose_guard("unknown", "exit code 2: shader cache corrupted", state, now=NOW) is None
    assert not path.exists()
    with pytest.raises(guards.GuardError):
        guards.accept_proposal(root, path.stem, state)


# -- review fixes: free text is not a quota stop, the latest log line wins -------------------

LANE_PATTERNS = ("RESOURCE_EXHAUSTED", "429", "rate limit", "usage limit")  # the config default


@pytest.mark.parametrize("answer", [
    "Added a rate limiter to the upload endpoint. Tests pass.",
    "The client now backs off when the API answers 429 Too Many Requests; tests pass.",
    "Fixed the usage limit banner on the account page.",
])
def test_a_clean_report_about_rate_limits_is_work_not_quota(answer):
    assert kind(0, "", answer, quota_patterns=LANE_PATTERNS) == OK


def test_a_clean_report_about_a_content_filter_is_work():
    assert kind(0, "", "Fixed the content filter settings page; all tests pass.") == OK


@pytest.mark.parametrize("answer", [
    "You've hit your usage limit. Try again in 2 hours.",
    "Error: 429 Too Many Requests",
    "[API Error: rate_limit_exceeded]",
])
def test_an_answer_that_is_only_the_vendor_stop_message_is_quota(answer):
    assert kind(0, "", answer, quota_patterns=LANE_PATTERNS) == "quota"


def test_a_retried_rate_limit_does_not_outrank_the_final_build_error():
    log = "\n".join([
        "stream error: 429 Too Many Requests; retrying in 2s", "reconnected",
        *[f"compiling module {i}" for i in range(50)],
        "src/app.cs(12,5): error CS1002: ; expected", "Build FAILED.",
    ])
    result = classify({"exit_code": 1}, log, "")
    assert result.kind == "build-broken" and result.evidence == "Build FAILED."
    assert classify(1, "error CS1002: ; expected\nERROR: You've hit your usage limit.").kind == "quota"  # last wins


def test_lane_patterns_match_whole_words_in_the_log_only():
    assert kind(1, "building the rate limiter\nexit 1", quota_patterns=["rate limit"]) == "unknown"
    assert kind(1, "vendor: rate limit hit for this key", quota_patterns=["rate limit"]) == "quota"
    assert kind(1, "", "rate limit for this key", quota_patterns=["rate limit"]) == "unknown"  # never in the answer


def test_a_stated_technical_limit_is_its_own_class():
    answer = ('I can\'t unlock this device by software: the bootloader reports "Flashing Unlock is not allowed" '
              "(error code 0x7), and the vendor manual, chapter 4, says the partition is read-only.")
    result = classify(0, "", answer)
    assert result.kind == "limit" and result.handling.action == "warn"
    report = "Fixed the loader. Before the fix it returned \"E_ACCESSDENIED\" (error 0x5) on the first call."
    assert kind(0, "", report) == OK  # error codes in a report of work are not a limit
