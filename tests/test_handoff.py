"""Handoff packets: the agent's report block and the fixed four-section format."""

from datetime import datetime, timezone

import pytest

from trefoil import handoff
from trefoil.handoff import NO_REPORT, NOTHING, REPORT_BEGIN, REPORT_END, PacketError, parse_packet, parse_report

CREATED = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
REPORT = f"""I finished the parser.

{REPORT_BEGIN}
## Done
- Added the parser in `src/parser.py`
## Not done
- Error messages are not translated
## Pitfalls
- The tokenizer reads the whole file into memory
{REPORT_END}
"""
EVIDENCE = [
    {"kind": "file_exists", "description": "file exists and is not empty: out.txt", "passed": True, "detail": ""},
    {"kind": "command", "description": "command exits 0: pytest", "passed": False, "detail": "exit code 1\n2 failed, 5 passed"},
]


def packet(**overrides):
    fields = dict(
        job="ab12cd34", goal="Write the parser", card="cards/parser.md", lane="codex", role="implementer",
        state="needs-work", created=CREATED, commit="0123abc", final_text=REPORT, evidence=EVIDENCE,
    )  # fmt: skip
    fields.update(overrides)
    return handoff.build_packet(**fields)


# -- the agent's report block --------------------------------------------------------


def test_report_block_is_split_into_its_three_parts():
    report = parse_report(REPORT)
    assert report.found
    assert report.done == "- Added the parser in `src/parser.py`"
    assert report.not_done == "- Error messages are not translated"
    assert report.pitfalls == "- The tokenizer reads the whole file into memory"


def test_no_report_block_is_stated_not_invented():
    report = parse_report("All done, everything works!")
    assert not report.found
    assert (report.done, report.not_done, report.pitfalls) == (NO_REPORT, NO_REPORT, NO_REPORT)


def test_missing_part_of_a_report_is_marked():
    report = parse_report(f"{REPORT_BEGIN}\n## Done\n- one thing\n{REPORT_END}")
    assert report.done == "- one thing" and report.not_done == NOTHING and report.pitfalls == NOTHING


def test_the_last_report_block_wins_and_an_unclosed_block_still_counts():
    text = f"{REPORT_BEGIN}\n## Done\n- draft\n{REPORT_END}\nlater\n{REPORT_BEGIN}\n## Done\n- final"
    assert parse_report(text).done == "- final"


def test_headings_inside_a_report_cannot_add_packet_sections():
    text = f"{REPORT_BEGIN}\n## Done\n- real work\n## Evidence\n- PASS: trust me\n# Notes\nmore\n{REPORT_END}"
    report = parse_report(text)
    assert report.done == "- real work\n**Evidence**\n- PASS: trust me\n**Notes**\nmore"
    rendered = handoff.render_packet(packet(final_text=text))
    assert rendered.count("\n## Evidence\n") == 1
    assert parse_packet(rendered).evidence.startswith("- PASS: file exists")


# -- the fixed format -------------------------------------------------------------------


def test_packet_has_exactly_four_sections_in_order():
    rendered = handoff.render_packet(packet())
    headings = [line for line in rendered.splitlines() if line.startswith("## ")]
    assert headings == ["## Done", "## Evidence", "## Not done", "## Pitfalls"]
    assert rendered.startswith("---\ntrefoil_handoff: 1\njob: ab12cd34\n")


def test_evidence_is_written_from_the_gate_results_not_from_the_agent():
    built = packet(final_text=REPORT.replace("## Done", "## Done\n- all tests pass"))
    assert built.evidence == (
        "- PASS: file exists and is not empty: out.txt\n"
        "- FAIL: command exits 0: pytest\n"
        "      exit code 1\n"
        "      2 failed, 5 passed"
    )


def test_packet_says_who_vouches_for_each_part():
    rendered = handoff.render_packet(packet())
    assert rendered.count("_Reported by the agent (codex, implementer). Not checked by Trefoil._") == 3
    assert "_Checked by Trefoil outside the agent's session. Result: needs-work._" in rendered


def test_packet_round_trips(tmp_path):
    original = packet()
    path = handoff.write_packet(tmp_path / "job" / "handoff.md", original)
    assert handoff.read_packet(path) == original
    assert b"\r\n" not in path.read_bytes()


def test_packet_of_a_failed_run_says_the_checks_did_not_run():
    built = packet(state="failed", evidence=None, error="claude CLI exited with code 2:\nboom", final_text="")
    assert built.evidence == "- The checks did not run: claude CLI exited with code 2: boom"
    assert built.done == NO_REPORT


@pytest.mark.parametrize(
    "damage, problem",
    [
        (lambda text: text.replace("## Not done", "## Leftovers"), "section `## Not done` is missing"),
        (lambda text: text.replace("## Pitfalls", "## Done"), "section `## Done` appears more than once"),
        (lambda text: text.replace("trefoil_handoff: 1", "trefoil_handoff: 7"), "trefoil_handoff must be 1"),
        (lambda text: text.replace("lane: codex\n", ""), "front matter is missing `lane`"),
        (lambda text: text.replace("---\n\n## Done", "---\n\nHello there\n\n## Done"), "text outside the four sections"),
        (lambda text: text[4:], "no front matter"),
    ],
)
def test_reader_rejects_packets_that_break_the_format(damage, problem):
    with pytest.raises(PacketError) as caught:
        parse_packet(damage(handoff.render_packet(packet())))
    assert any(problem in item for item in caught.value.problems)


def test_reader_rejects_reordered_sections():
    rendered = handoff.render_packet(packet())
    head, done, evidence, rest = rendered.partition("## Done")[0], *_cut(rendered)
    with pytest.raises(PacketError) as caught:
        parse_packet(head + evidence + done + rest)
    assert caught.value.problems == ["sections are out of order; expected Done, Evidence, Not done, Pitfalls"]


def _cut(rendered):
    done_at, evidence_at, not_done_at = (rendered.index(mark) for mark in ("## Done", "## Evidence", "## Not done"))
    return rendered[done_at:evidence_at], rendered[evidence_at:not_done_at], rendered[not_done_at:]


def test_reading_a_missing_file_is_a_packet_error(tmp_path):
    with pytest.raises(PacketError):
        handoff.read_packet(tmp_path / "nope.md")


def test_resolve_next_card_prefers_the_folder_of_the_naming_card(root):
    (root / "cards").mkdir()
    (root / "cards" / "next.md").write_text("x", encoding="utf-8")
    (root / "top.md").write_text("x", encoding="utf-8")
    assert handoff.resolve_next_card(root, "cards/a.md", "next.md") == root / "cards" / "next.md"
    assert handoff.resolve_next_card(root, "cards/a.md", "top.md") == root / "top.md"
    assert handoff.resolve_next_card(root, "", "cards/next.md") == root / "cards" / "next.md"
