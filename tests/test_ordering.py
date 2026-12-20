"""Release order (``[governor] order_file``) and ``after`` dependencies, against the fake pueue."""

import json
from datetime import timedelta
from pathlib import Path

import pytest

from trefoil import ordering
from trefoil.config import ConfigError
from trefoil.governor import HOLD, RELEASE, SKIP, SUCCEEDED_FILE, governor_settings_from_table

from conftest import make_config
from test_governor import FakePueue, folder, governor


@pytest.fixture
def pueue(clock):
    return FakePueue(clock, {"agents": 9})


def card(root, name, front):
    """A task folder whose TASK.md has front matter ``front`` (a dict)."""
    lines = ["---", *(f"{key}: {json.dumps(value)}" for key, value in front.items()), "---", "Do the work.", ""]
    return folder(root, name, brief="\n".join(lines))


# -- parsing ---------------------------------------------------------------------------


def test_order_files_in_toml_and_json(tmp_path):
    toml = tmp_path / "order.toml"
    toml.write_text('order = [12, "#7", "level-07", 12]\n', encoding="utf-8")
    assert ordering.load_order(toml) == ("12", "7", "level-07")
    as_list = tmp_path / "order.json"
    as_list.write_text('[3, "card-a"]', encoding="utf-8")
    assert ordering.load_order(as_list) == ("3", "card-a")
    as_table = tmp_path / "table.json"
    as_table.write_text('{"order": ["#4"]}', encoding="utf-8")
    assert ordering.load_order(as_table) == ("4",)
    assert ordering.read_order_file(as_list).unlisted == "hold"  # the default, also for a bare list
    toml.write_text('order = [1]\nunlisted = "after"\n', encoding="utf-8")
    assert ordering.read_order_file(toml) == ordering.OrderFile(("1",), "after")
    example = Path(__file__).parent.parent / "docs" / "examples" / "release-order.toml"
    shown = ordering.read_order_file(example)
    assert shown.unlisted == "hold" and shown.entries == ("schema-migration", "14", "docs-refresh")
    assert shown.after == {"14": ("schema-migration",)} and set(shown.held) == {"level-07", "15"}


@pytest.mark.parametrize("name, text, message", [
    ("bad.toml", "order = [", "is not valid TOML"),
    ("bad.json", "{", "is not valid JSON"),
    ("none.toml", 'unlisted = "after"\n', "must hold a list"),
    ("extra.toml", "order = [1]\nfirst = 1\n", "unknown key 'first'"),
    ("rule.json", '{"order": [1], "unlisted": "release"}', "unlisted must be \"hold\" or \"after\", not 'release'"),
    ("odd.json", "[1, true]", "True is not a task id or a card id"),
    ("neg.json", "[-3]", "-3 is not a task id"),
])
def test_an_unusable_order_file_says_why(tmp_path, name, text, message):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ordering.OrderError, match=message):
        ordering.load_order(path)
    with pytest.raises(ordering.OrderError, match="cannot be read"):
        ordering.load_order(tmp_path / "missing.toml")


def test_after_txt_lines_and_comments():
    text = "# tasks this one waits for\n12\n#7  # the build\nlevel-07 # a card id\n\n#not-an-id\n"
    assert ordering.after_lines(text) == ["12", "#7", "level-07"]
    notes: list[str] = []
    assert ordering.parse_after(["12", "#7", 7, 3.5, "level-07"], "AFTER.txt", notes) == ("12", "7", "level-07")
    assert notes == ["after entry 3.5 in AFTER.txt is not a task id or a card id; ignored"]


def test_cycles_are_found_with_every_member():
    cycles = ordering.find_cycles({1: [2], 2: [3], 3: [1], 4: [1], 5: [5]})
    assert cycles == {1: (1, 2, 3, 1), 2: (2, 3, 1, 2), 3: (3, 1, 2, 3), 5: (5, 5)}
    assert ordering.describe_cycle(cycles[1]) == "#1 -> #2 -> #3 -> #1"
    assert ordering.find_cycles({1: [2], 2: [3]}) == {}


def test_the_order_file_setting_is_checked(root):
    config = make_config(root, lanes={"codex": {}})
    assert governor_settings_from_table({"order_file": "release-order.toml"}, config).order_file == "release-order.toml"
    with pytest.raises(ConfigError) as error:
        governor_settings_from_table({"order_file": "order.yaml"}, config)
    assert "[governor] order_file must end in .toml or .json" in error.value.problems
    with pytest.raises(ConfigError):
        governor_settings_from_table({"order_file": 3}, config)


# -- order file ------------------------------------------------------------------------


def test_listed_tasks_go_first_in_file_order_and_the_rest_keep_theirs(root, clock, pueue):
    (root / "release-order.toml").write_text('order = [4, "card-b"]\n', encoding="utf-8")
    pueue.add(1, priority=5, root=root)
    pueue.add(2, root=root)
    pueue.add(3, folder=card(root, "b", {"id": "card-b"}), root=root)
    pueue.add(4, root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 1}}, table={"order_file": "release-order.toml"})
    result = gov.tick("shadow")
    assert result.released == (4,)
    assert "order position 1 of 2 (release-order.toml)" in result.decision(4).notes
    assert "order position 2 of 2 (release-order.toml)" in result.decision(3).notes
    assert not any(note.startswith("order position") for note in result.decision(1).notes)
    order = [decision.task_id for decision in result.decisions]
    assert order[:2] == [4, 3] and order[2:] == [1, 2]  # unlisted: priority, then id

    pueue.set(4, status="Running", started=clock())
    pueue.set(4, status="Done", result="Success")
    assert gov.tick("shadow").released == (3,)


def test_a_held_listed_task_does_not_block_the_next_one(root, clock, pueue):
    (root / "order.json").write_text("[2, 1]", encoding="utf-8")
    pueue.add(1, root=root)
    pueue.add(2, folder=folder(root, "x", ["slot:engine"]), root=root)
    pueue.add(9, "Running", folder=folder(root, "y", ["slot:engine"]), started=clock() - timedelta(minutes=5), root=root)
    gov = governor(root, clock, pueue,
                   lanes={"codex": {"max_parallel": 3}}, table={"order_file": "order.json"})
    result = gov.tick("shadow")
    assert result.decision(2).action == HOLD and result.released == (1,)


def test_unlisted_tasks_are_held_by_default_so_they_never_take_a_listed_tasks_turn(root, clock, pueue):
    # a slot frees; the oldest candidate is a task the lead parked outside the order file
    (root / "release-order.toml").write_text("order = [12, 13]\n", encoding="utf-8")
    pueue.add(5, root=root)
    pueue.add(12, root=root)
    pueue.add(13, root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 1}}, table={"order_file": "release-order.toml"})
    result = gov.tick("run")
    assert result.released == (12,)
    assert result.decision(5).action == HOLD
    assert result.decision(5).reasons == (
        'not in the order file (release-order.toml); unlisted tasks are held (unlisted = "hold")',)
    pueue.set(12, status="Done", result="Success")
    pueue.set(13, status="Done", result="Success")
    later = gov.tick("run")
    assert later.released == () and later.decision(5).action == HOLD  # held while the file is in use
    (root / "release-order.toml").unlink()
    assert gov.tick("run").released == (5,)  # no order file: the usual order again


def test_unlisted_after_waits_for_every_listed_task_then_keeps_its_usual_place(root, clock, pueue):
    (root / "release-order.toml").write_text('order = [12, 13]\nunlisted = "after"\n', encoding="utf-8")
    pueue.add(5, root=root)
    pueue.add(6, priority=3, root=root)
    pueue.add(12, root=root)
    pueue.add(13, folder=folder(root, "eng", ["slot:engine"]), root=root)
    pueue.add(9, "Running", folder=folder(root, "busy", ["slot:engine"]), started=clock() - timedelta(minutes=5),
              root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 4}}, table={"order_file": "release-order.toml"})
    result = gov.tick("shadow")
    assert result.released == (12,)  # 13 is held for its slot, so the unlisted tasks still wait for it
    assert result.decision(5).reasons == ('not in the order file (release-order.toml); released after every listed '
                                          'task, and #13 has not started yet (unlisted = "after")',)
    assert result.decision(6).action == HOLD
    pueue.set(9, status="Done", result="Success")
    pueue.set(12, status="Running", started=clock())
    second = gov.tick("shadow")
    assert second.released == (13,)  # the last listed task goes first; one release per lane per pass
    assert "lane codex already released task 13 in this pass" in second.decision(6).reasons
    pueue.set(13, status="Running", started=clock())
    assert gov.tick("shadow").released == (6,)  # every listed task started: the rest by priority, then id
    pueue.set(6, status="Running", started=clock())
    assert gov.tick("shadow").released == (5,)


def order_notes(result):
    return [note for note in result.notes if "release-order.toml" in note]


def test_a_missing_order_file_means_no_order_file_and_says_so_once(root, clock, pueue):
    pueue.add(1, root=root)
    pueue.add(2, root=root)
    gov = governor(root, clock, pueue, table={"order_file": "release-order.toml"})
    result = gov.tick("shadow")
    assert result.released == (1,)  # the usual order: nothing is held for a file that is not there
    [note] = order_notes(result)
    assert "cannot be read" in note and "no order file is in use and the usual order is used" in note
    again = gov.tick("shadow")
    assert again.released == (1,) and not order_notes(again)  # one note per episode, not one per tick


@pytest.mark.parametrize("text, why", [
    ("order = [", "is not valid TOML"),
    ('order = [2]\nunlisted = "later"\n', "unlisted must be"),
    ("order = [2]\nfirst = 1\n", "unknown key 'first'"),
    (None, "cannot be read"),  # something is at the path, but it cannot be opened as a file
])
def test_an_order_file_that_exists_but_cannot_be_used_holds_every_release(root, clock, pueue, text, why):
    path = root / "release-order.toml"
    if text is None:
        path.mkdir()
    else:
        path.write_text(text, encoding="utf-8")
    pueue.add(1, root=root)
    pueue.add(2, status="Queued", root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 3}}, table={"order_file": "release-order.toml"})
    first = gov.tick("run")
    assert first.released == ()
    for task_id in (1, 2):
        decision = first.decision(task_id)
        assert decision.action == HOLD
        [reason] = decision.reasons
        assert reason.startswith("the order file cannot be used: ") and why in reason
        assert reason.endswith("every new release is held until the file is fixed or removed")
    assert pueue.tasks[2]["status"] == "Stashed"  # a held queued task is stashed, as for any hold
    [note] = order_notes(first)
    assert why in note and "every new release is held" in note
    second = gov.tick("run")
    assert second.released == () and second.decision(1).action == HOLD
    assert not order_notes(second)  # one note per episode, not one per tick

    if text is None:
        path.rmdir()
    path.write_text("order = [2, 1]\n", encoding="utf-8")
    third = gov.tick("run")
    assert third.released == (2,)  # one release per lane per pass, in the file's order
    assert order_notes(third) == ["order file release-order.toml can be read again; releases follow it"]

    path.write_text("order = [", encoding="utf-8")
    fourth = gov.tick("run")
    assert fourth.released == () and fourth.decision(1).action == HOLD
    assert len(order_notes(fourth)) == 1  # a new episode says so again, once


def test_a_paused_task_is_still_resumed_while_the_order_file_cannot_be_used(root, clock, pueue):
    (root / "release-order.toml").write_text("order = [", encoding="utf-8")
    pueue.add(1, "Paused", started=clock() - timedelta(minutes=5), root=root)
    pueue.add(2, root=root)
    gov = governor(root, clock, pueue, table={"order_file": "release-order.toml"}, paused_by_governor=[1])
    result = gov.tick("shadow")
    assert result.released == (1,)  # admitted before it was paused: the order file never governed its resume
    assert result.decision(2).action == HOLD
    assert result.decision(2).reasons[0].startswith("the order file cannot be used: ")


def test_hold_with_nothing_listed_queued_holds_everything_and_says_so(root, clock, pueue):
    (root / "release-order.toml").write_text('order = [77, "not-submitted-yet", 9]\n', encoding="utf-8")
    pueue.add(1, root=root)
    pueue.add(2, root=root)
    pueue.add(9, "Running", started=clock() - timedelta(minutes=5), root=root)  # listed, but no longer queued
    result = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 3}},
                      table={"order_file": "release-order.toml"}).tick("shadow")
    assert result.released == ()
    for task_id in (1, 2):
        assert result.decision(task_id).action == HOLD
        assert result.decision(task_id).reasons == (
            'not in the order file (release-order.toml); unlisted tasks are held (unlisted = "hold"); '
            'the order file lists nothing that is queued',)


def test_order_entries_that_are_not_queued_are_skipped(root, clock, pueue):
    (root / "order.toml").write_text('order = [77, "not-yet-queued", 2]\n', encoding="utf-8")
    pueue.add(1, root=root)
    pueue.add(2, root=root)
    result = governor(root, clock, pueue, table={"order_file": "order.toml"}).tick("shadow")
    assert result.released == (2,)
    assert "order position 1 of 3 (order.toml)" in result.decision(2).notes


def test_an_ambiguous_name_in_the_order_file_is_noted_not_guessed(root, clock, pueue):
    (root / "order.toml").write_text('order = ["twin", 1]\n', encoding="utf-8")
    pueue.add(1, label="twin", root=root)
    pueue.add(2, label="twin", root=root)
    result = governor(root, clock, pueue, table={"order_file": "order.toml"}).tick("shadow")
    assert "order file: 'twin' names more than one task (#1, #2); use a task id" in result.notes
    assert "order position 1 of 2 (order.toml)" in result.decision(1).notes


# -- after -----------------------------------------------------------------------------


def test_after_waits_until_every_predecessor_succeeded(root, clock, pueue):
    pueue.add(5, "Running", started=clock() - timedelta(minutes=5), root=root)
    pueue.add(6, "Queued", root=root)
    waiter = folder(root, "w")
    (root / "work" / "w" / "AFTER.txt").write_text("5\n#6\n", encoding="utf-8")
    pueue.add(9, folder=waiter, root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 4}})
    first = gov.tick("shadow").decision(9)
    assert first.action == HOLD
    assert "waiting for #5 (Running)" in first.reasons and "waiting for #6 (Queued)" in first.reasons
    pueue.set(5, status="Done", result="Success")
    second = gov.tick("shadow").decision(9)
    assert second.action == HOLD and "waiting for #6 (Queued)" in second.reasons
    assert not any("#5" in reason for reason in second.reasons)
    pueue.set(6, status="Done", result="Success")
    assert gov.tick("shadow").decision(9).action == RELEASE


def test_a_failed_or_killed_predecessor_keeps_the_task_held_never_failed(root, clock, pueue):
    pueue.add(5, "Done", result={"Failed": 1}, root=root)
    pueue.add(9, folder=card(root, "w", {"after": [5]}), root=root)
    gov = governor(root, clock, pueue)
    result = gov.tick("run")
    decision = result.decision(9)
    assert decision.action == HOLD and decision.reasons[0].startswith("waiting: #5 failed (Done (Failed, exit 1))")
    assert result.released == () and pueue.tasks[9]["status"] == "Stashed"
    assert not any(call[0] in ("kill", "remove") for call in pueue.release_calls)
    pueue.set(5, result="Killed")
    assert gov.tick("run").decision(9).reasons[0].startswith("waiting: #5 failed")
    pueue.set(5, result="Success")  # the owner restarted it and it passed
    assert gov.tick("run").released == (9,)


def test_after_by_card_id_label_or_folder_name(root, clock, pueue):
    pueue.add(1, "Running", folder=card(root, "build-x", {"id": "card-build"}), started=clock(), root=root)
    pueue.add(2, "Running", label="docs", started=clock(), root=root)
    pueue.add(3, "Running", folder=folder(root, "assets-7"), started=clock(), root=root)
    pueue.add(9, folder=card(root, "w", {"after": ["card-build", "docs", "assets-7"]}), root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 9}})
    assert gov.tick("shadow").decision(9).reasons == (
        "waiting for #1 (Running)", "waiting for #2 (Running)", "waiting for #3 (Running)")


def test_after_txt_wins_over_the_card_field(root, clock, pueue):
    pueue.add(1, "Running", started=clock(), root=root)
    pueue.add(2, "Done", root=root)
    name = card(root, "w", {"after": [1]})
    (root / "work" / name / "AFTER.txt").write_text("2\n", encoding="utf-8")
    pueue.add(9, folder=name, root=root)
    assert governor(root, clock, pueue, lanes={"codex": {"max_parallel": 4}}).tick("shadow").decision(9).action == RELEASE


def test_a_cycle_is_refused_with_the_cycle_spelled_out(root, clock, pueue):
    pueue.add(1, folder=card(root, "a", {"after": [2]}), root=root)
    pueue.add(2, folder=card(root, "b", {"after": [3]}), root=root)
    pueue.add(3, folder=card(root, "c", {"after": [1]}), root=root)
    pueue.add(4, folder=card(root, "d", {"after": [1]}), root=root)
    result = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 4}}).tick("run")
    assert result.decision(1).action == SKIP
    assert result.decision(1).reasons[0].startswith("after: cycle #1 -> #2 -> #3 -> #1;")
    assert result.decision(2).reasons[0].startswith("after: cycle #2 -> #3 -> #1 -> #2;")
    assert result.decision(4).action == HOLD and result.decision(4).reasons == ("waiting for #1 (Stashed)",)
    assert result.released == ()


def test_a_missing_predecessor_holds_unless_it_was_seen_succeeding(root, clock, pueue):
    pueue.add(5, "Running", started=clock(), root=root)
    pueue.add(9, folder=card(root, "w", {"after": [5, 77, "nobody"]}), root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 4}})
    reasons = gov.tick("shadow").decision(9).reasons
    assert "waiting for #77: it is not in the queue and no record shows that it succeeded " \
           "(take it out of the after list if it is done)" in reasons
    assert "after: 'nobody' names no task in the queue (no task id, card id, label or folder of that name)" in reasons

    (root / "work" / "w" / "TASK.md").write_text("---\nafter: [5]\n---\n", encoding="utf-8")
    pueue.set(5, status="Done", result="Success")
    gov.tick("shadow")
    saved = json.loads((root / ".trefoil" / SUCCEEDED_FILE).read_text(encoding="utf-8"))
    assert "5" in saved["succeeded"]
    del pueue.tasks[5]  # the owner ran `pueue clean`
    fresh = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 4}})  # a restart reads the record
    assert fresh.tick("shadow").decision(9).action == RELEASE


def test_shadow_explain_writes_no_succeeded_record(root, clock, pueue):
    pueue.add(5, "Done", root=root)
    governor(root, clock, pueue, record=False).tick("shadow")
    assert not (root / ".trefoil" / SUCCEEDED_FILE).exists()


def test_a_reused_task_id_is_read_live_not_from_the_record(root, clock, pueue):
    pueue.add(5, "Done", root=root)
    pueue.add(9, folder=card(root, "w", {"after": [5]}), root=root)
    gov = governor(root, clock, pueue)
    gov.tick("shadow")
    pueue.add(5, "Running", started=clock(), root=root)  # same id, new work
    assert gov.tick("shadow").decision(9).reasons == ("waiting for #5 (Running)",)


# -- table entries, the held list and a release script's JSON (D75) ----------------------------------

RELEASE_SCRIPT = {  # the shape an existing release script writes: id, why, after_done, a held list, its own keys
    "generated_at": "2026-01-05T12:00:00Z",
    "order": [
        {"id": 2, "why": "uses the schema   from #1", "after_done": 1},
        {"id": 1, "why": "the schema first", "after_done": None},
        {"id": 3, "why": "docs", "owner": "lead"},
    ],
    "held": [{"id": 4, "why": "held until the owner finishes a play-test"}],
}


def test_order_entries_may_be_tables_with_a_why_an_after_and_a_held_list(tmp_path):
    toml = tmp_path / "order.toml"
    toml.write_text('note = "for the owner: read top to bottom"\n'
                    'order = [{ task = 12, why = "the schema first", after = [11, "#10"] }, 11, "level-07"]\n'
                    'held = [{ task = 13, why = "until the play-test" }, 14]\nheld_why = "parked"\n', encoding="utf-8")
    found = ordering.read_order_file(toml)
    assert found.entries == ("12", "11", "level-07") and found.unlisted == "hold"
    assert found.why == {"12": "the schema first"} and found.after == {"12": ("11", "10")}
    assert found.held == {"13": "until the play-test", "14": "parked"} and found.notes == ()

    script = tmp_path / "order.json"
    script.write_text(json.dumps(RELEASE_SCRIPT), encoding="utf-8")
    found = ordering.read_order_file(script)
    assert found.entries == ("2", "1", "3")
    assert found.why == {"2": "uses the schema from #1", "1": "the schema first", "3": "docs"}
    assert found.after == {"2": ("1",)} and found.held == {"4": "held until the owner finishes a play-test"}
    assert found.notes == (
        "key 'generated_at' is not read (Trefoil reads order, unlisted, held, held_why, note); it is ignored",
        "key 'owner' in order entry '3' is not read (Trefoil reads task, id, why, after, after_done, note); it is ignored")
    # plain entries read exactly as before
    toml.write_text('order = [12, "#7", "level-07"]\n', encoding="utf-8")
    assert ordering.read_order_file(toml) == ordering.OrderFile(("12", "7", "level-07"))


@pytest.mark.parametrize("name, text, message", [
    ("extra.toml", 'order = [1]\nheld_until = [2]\n', "unknown key 'held_until'"),  # TOML still fails closed
    ("entry.toml", 'order = [{ task = 1, owner = "x" }]\n', "unknown key 'owner' in order entry '1'"),
    ("noid.json", '{"order": [{"why": "x"}]}', "needs one task id or card id"),
    ("both.json", '{"order": [{"task": 1, "id": 2}]}', "needs one task id or card id"),
    ("why.json", '{"order": [{"id": 1, "why": 3}]}', "why of order entry '1' must be text"),
    ("after.json", '{"order": [{"id": 1, "after_done": true}]}', "after_done of order entry '1': True is not"),
    ("held.toml", 'order = [1]\nheld = 2\n', "held must be a list"),
    ("heldwhy.toml", 'order = [1]\nheld = [2]\nheld_why = 3\n', "held_why must be text"),
])
def test_a_table_entry_or_held_list_that_cannot_be_read_fails_closed(tmp_path, name, text, message):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ordering.OrderError, match=message):
        ordering.read_order_file(path)


def test_an_after_done_in_the_order_file_holds_the_task_until_its_predecessor_succeeded(root, clock, pueue):
    (root / "order.json").write_text(json.dumps(RELEASE_SCRIPT), encoding="utf-8")
    for task_id in (1, 2):
        pueue.add(task_id, root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 3}}, table={"order_file": "order.json"})
    first = gov.tick("shadow")
    assert first.released == (1,)  # 2 is listed first but waits for 1
    waiting = first.decision(2)
    assert waiting.action == HOLD
    assert waiting.reasons == ("waiting for #1 (Stashed) (order file order.json: uses the schema from #1)",)
    assert "order position 1 of 3 (order.json): uses the schema from #1" in waiting.notes
    assert "order file order.json: after 1 (released only once each of these succeeded)" in waiting.notes
    assert "order position 2 of 3 (order.json): the schema first" in first.decision(1).notes
    unread = [note for note in first.notes if "is not read" in note]
    assert len(unread) == 2 and all(note.startswith("order file order.json: key ") for note in unread)
    assert not [note for note in gov.tick("shadow").notes if "is not read" in note]  # each named once

    pueue.set(1, status="Running", started=clock())
    assert gov.tick("shadow").decision(2).reasons[0].startswith("waiting for #1 (Running) (order file order.json")
    pueue.set(1, status="Done", result={"Failed": 1})
    assert gov.tick("shadow").decision(2).reasons[0].startswith("waiting: #1 failed")  # held, never failed
    pueue.set(1, status="Done", result="Success")
    assert gov.tick("shadow").decision(2).action == RELEASE


def test_a_held_entry_is_held_with_its_reason_until_it_leaves_the_list(root, clock, pueue):
    path = root / "release-order.toml"
    path.write_text('order = [1, 2]\nunlisted = "after"\nheld = [{ task = 2, why = "until the play-test" }, 3]\n'
                    'held_why = "the owner keeps it back"\n', encoding="utf-8")
    for task_id in (1, 2, 3, 4):
        pueue.add(task_id, root=root)
    gov = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 4}}, table={"order_file": "release-order.toml"})
    result = gov.tick("run")
    assert result.released == (1,)
    assert result.decision(2).reasons == ("owner held (release-order.toml): until the play-test",)
    assert result.decision(3).reasons == ("owner held (release-order.toml): the owner keeps it back",)
    assert pueue.tasks[2]["status"] == "Stashed"
    pueue.set(1, status="Running", started=clock())
    clock.advance(seconds=30)
    # the held listed task does not keep an unlisted one waiting (unlisted = "after")
    assert gov.tick("run").released == (4,)

    path.write_text('order = [1, 2]\nunlisted = "after"\n', encoding="utf-8")  # the owner lifts the hold
    clock.advance(seconds=30)
    assert gov.tick("run").released == (2,)


def test_a_held_name_for_two_tasks_holds_both(root, clock, pueue):
    (root / "order.toml").write_text('order = [3]\nunlisted = "after"\nheld = ["twin"]\n', encoding="utf-8")
    pueue.add(1, label="twin", root=root)
    pueue.add(2, label="twin", root=root)
    pueue.add(3, root=root)
    result = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 3}}, table={"order_file": "order.toml"}).tick(
        "shadow")
    assert result.released == (3,)
    for task_id in (1, 2):
        assert result.decision(task_id).reasons[0].startswith("owner held (order.toml): listed under held")
    assert "order file: held entry 'twin' names more than one task (#1, #2); each of them is held" in result.notes


def test_the_why_and_the_owner_hold_are_grouped_with_the_order_in_the_agreement_report():
    from trefoil import agreement

    order = agreement.ORDER
    assert agreement.reason_group(["owner held (order.json): until the CPU bench is free"]) == (order, False)
    assert agreement.reason_group(["waiting for #11 (Running) (order file order.json: frees RAM)"]) == (order, False)
    assert agreement.reason_group(["waiting: #11 failed (Done (Failed, exit 1)); it stays held"]) == (order, False)


def test_gov_explain_and_the_report_show_the_why(root):
    from test_cli_gov import CONFIG, Cli, add
    from test_wiring import TIME_BOX

    (root / "trefoil.toml").write_text(CONFIG.replace(
        "[governor.groups]", '[governor]\norder_file = "order.json"\n\n[governor.groups]'), encoding="utf-8")
    (root / "order.json").write_text(json.dumps(RELEASE_SCRIPT), encoding="utf-8")
    cli = Cli(root)
    add(cli, 1, "schema", f"Write the schema.\n{TIME_BOX}\n")
    add(cli, 2, "use", f"Use the schema.\n{TIME_BOX}\n")
    add(cli, 4, "parked", f"Tune the level.\n{TIME_BOX}\n")
    code, out, _ = cli("gov", "explain", "2")
    assert code == 0 and "  - waiting for #1 (Stashed) (order file order.json: uses the schema from #1)" in out
    assert "  note: order position 1 of 3 (order.json): uses the schema from #1" in out
    cli("gov", "shadow", "--once")
    code, out, _ = cli("report", "--no-deliver")
    assert code == 0
    assert "owner held (order.json): held until the owner finishes a play-test" in out
    assert "(order file order.json: uses the schema from #1)" in out
