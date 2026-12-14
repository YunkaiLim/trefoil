"""Executor preflight notes and the gate that requires them. Synthetic notes only."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest

from trefoil.preflight import (
    MAX_LINES,
    PREFLIGHT_FILE,
    TRIGGERS,
    PreflightError,
    check_folder,
    gate,
    parse_preflight,
)

NOTE = """# Preflight
Brief: b-7 v2
## Understood
Uploads retry twice on a timeout. Check: `uv run pytest tests/test_upload.py -q` exits 0 (fails now: 1 failed).
## Risks
- "retry twice" vs `src/upload/client.py:40` already retries once -> I read it as two retries in total.
## Missing
- none
## Plan
1. Add the retry loop in `src/upload/client.py`.
2. Add a test for two timeouts.
## Verdict
go
"""
NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


def test_a_go_note_is_read_in_full():
    note = parse_preflight(NOTE)
    assert note.go and not note.blocked and note.status == "go" and note.reason == ""
    assert note.understood.startswith("Uploads retry twice")
    assert note.risks == ('"retry twice" vs `src/upload/client.py:40` already retries once -> I read it as two retries in total.',)
    assert note.missing == () and len(note.plan) == 2 and note.notes == ()
    assert note.to_dict()["plan"][1] == "Add a test for two timeouts."


def test_label_lines_bold_labels_and_go_with_notes_are_accepted():
    note = parse_preflight(
        "**Understood:** fix the parser; `pytest -q` exits 0\n"
        "Concerns: none\n"
        "Missing inputs: nothing\n"
        "My plan:\n- edit `parser.py`\n- add a test\n"
        "Status: GO-WITH-NOTES\n"
    )
    assert note.go and note.risks == () and note.missing == () and note.plan == ("edit `parser.py`", "add a test")


def test_a_blocked_note_keeps_its_reason():
    note = parse_preflight(NOTE.replace("## Verdict\ngo", "## Verdict\nblocked: missing input: the API key file is not in the folder"))
    assert note.blocked and note.reason == "missing input: the API key file is not in the folder"
    held = parse_preflight(NOTE.replace("## Verdict\ngo", "Verdict: HOLD (3: write path locked by b-9)"))
    assert held.blocked and held.reason == "3: write path locked by b-9"


def test_the_verdict_may_be_the_last_line_alone():
    text = NOTE.replace("## Verdict\ngo\n", "go\n")
    assert parse_preflight(text).go
    text = NOTE.replace("## Verdict\ngo\n", "blocked: the bug does not reproduce\n")
    assert parse_preflight(text).blocked


def test_chinese_labels_are_read():
    note = parse_preflight("## 理解\n修复上传重试，`pytest -q` 通过\n## 风险\n- 无\n## 缺少\n- 无\n## 计划\n1. 修改 `client.py`\n## 结论\ngo\n")
    assert note.go and note.risks == () and note.missing == () and note.plan == ("修改 `client.py`",)


def test_every_problem_is_listed():
    with pytest.raises(PreflightError) as caught:
        parse_preflight("# Preflight\n## Understood\n\n## Plan\n## Verdict\nblocked\n")
    problems = "\n".join(caught.value.problems)
    for expected in ("Understood part is empty", "no Risks part", "no Missing part", "blocked but gives no reason"):
        assert expected in problems, expected
    with pytest.raises(PreflightError, match="no verdict"):
        parse_preflight(NOTE.replace("## Verdict\ngo\n", ""))
    with pytest.raises(PreflightError, match="must be 'go' or 'blocked"):
        parse_preflight(NOTE.replace("## Verdict\ngo", "## Verdict\nmaybe later"))
    with pytest.raises(PreflightError, match="Plan part is empty"):
        parse_preflight(NOTE.replace("1. Add the retry loop in `src/upload/client.py`.\n2. Add a test for two timeouts.\n", ""))


def test_long_notes_and_risks_without_evidence_are_noted_not_refused():
    padded = NOTE.replace("## Plan\n", "## Plan\n" + "".join(f"{n}. step {n}\n" for n in range(3, 20)))
    risk = next(line for line in NOTE.splitlines() if line.startswith('- "retry twice"'))
    note = parse_preflight(padded.replace(risk, "- I have a feeling about the retry count"))
    assert any(f"the protocol asks for {MAX_LINES} or fewer" in item for item in note.notes)
    assert any("risk without a quote or evidence" in item for item in note.notes)


def test_crlf_and_a_byte_order_mark_are_fine():
    assert parse_preflight("﻿" + NOTE.replace("\n", "\r\n")).go


def test_six_hold_triggers_are_documented():
    assert len(TRIGGERS) == 6


# -- the gate -------------------------------------------------------------------------------------


def test_only_the_executor_needs_a_note():
    for seat in ("commander", "writer", None):
        result = gate(seat, None)
        assert result.passed and not result.required


def test_the_gate_judges_the_note():
    missing = gate("executor", None)
    assert missing.required and not missing.passed and PREFLIGHT_FILE in missing.detail
    ok = gate("executor", NOTE)
    assert ok.passed and ok.preflight.go and ok.detail == "preflight says go"
    blocked = gate("executor", NOTE.replace("## Verdict\ngo", "## Verdict\nblocked: write path locked"))
    assert not blocked.passed and blocked.held and "write path locked" in blocked.detail
    broken = gate("executor", "## Plan\n- x\n")
    assert not broken.passed and not broken.held and broken.problems and "does not follow the protocol" in broken.detail
    assert broken.to_dict()["problems"] == list(broken.problems)


def test_a_note_from_an_earlier_run_does_not_count():
    stale = gate("executor", NOTE, written_at=NOW - timedelta(minutes=5), started_at=NOW)
    assert not stale.passed and "predates this run" in stale.detail
    assert gate("executor", NOTE, written_at=NOW + timedelta(minutes=1), started_at=NOW).passed


def test_check_folder_reads_the_note_and_its_time(tmp_path):
    assert not check_folder("executor", tmp_path).passed
    path = tmp_path / PREFLIGHT_FILE
    path.write_text(NOTE, encoding="utf-8")
    written = NOW.timestamp()
    os.utime(path, (written, written))
    assert check_folder("executor", tmp_path, started_at=NOW - timedelta(minutes=1)).passed
    assert not check_folder("executor", tmp_path, started_at=NOW + timedelta(minutes=1)).passed
    assert check_folder("writer", tmp_path).required is False
