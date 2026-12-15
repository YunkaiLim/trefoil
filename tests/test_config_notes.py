"""Notes about the config are said once per config load, and again when the config file
changes (D48). Offline: a fake queue, a fake hardware backend and a temporary project."""

import json

from trefoil import confignotes
from trefoil.governor import CONFIG_NOTES_EVENT, HOLD, LOG_FILE

from test_cli_gov import CONFIG, Cli, add
from test_governor import FakePueue, folder, governor
from test_wiring import TIME_BOX

RULES = [{"pattern": "(?i)engine", "resources": ["ram_mb:4000"]},
         {"pattern": "(?i)render", "resources": ["ram_mb:6000"]}]
OVERLAP = ("[governor.infer]: ram_mb is given more than once (4000, 6000); the larger value, 6000, is used "
           "(conservative)")
DRIFT = "group agents parallel is 8, lane codex cap is 1"
BRIEF = "Open the engine and render the hero shot.\n"


def queue(root, clock, count=3):
    pueue = FakePueue(clock)
    pueue.groups["agents"]["parallel_tasks"] = 8
    for task_id in range(1, count + 1):
        pueue.add(task_id, folder=folder(root, f"t{task_id}", brief=BRIEF), root=root)
    return pueue


def overlapping(root, clock, pueue, **kwargs):
    return governor(root, clock, pueue, lanes={"codex": {"max_parallel": 1}}, table={"infer": RULES}, **kwargs)


def config_rows(root):
    path = root / ".trefoil" / LOG_FILE
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return [row for row in rows if row.get("event") == CONFIG_NOTES_EVENT]


# -- the tracker ----------------------------------------------------------------------------------


def test_a_note_is_fresh_once_per_mode_until_the_file_changes(tmp_path):
    path = tmp_path / "trefoil.toml"
    path.write_text("[lanes.a]\n", encoding="utf-8")
    said = confignotes.Said(path)
    assert said.refresh() is False
    assert said.fresh("shadow", ["one", "two", "one"]) == ("one", "two")
    assert said.fresh("shadow", ["two", "three"]) == ("three",)
    assert said.fresh("run", ["one"]) == ("one",)  # each mode has its own readers
    assert said.said("shadow") == ("one", "two", "three")

    path.write_text("[lanes.a]\n", encoding="utf-8")  # written again with the same content: not a change
    assert said.refresh() is False and said.fresh("shadow", ["one"]) == ()

    path.write_text("[lanes.b]\n", encoding="utf-8")
    assert said.refresh() is True
    assert said.fresh("shadow", ["one"]) == ("one",)
    assert said.refresh() is True and said.fresh("shadow", ["one"]) == ()  # still changed, but already said


def test_a_missing_file_and_one_that_appears(tmp_path):
    path = tmp_path / "trefoil.toml"
    said = confignotes.Said(path)
    assert said.fresh("shadow", ["one"]) == ("one",) and said.refresh() is False
    path.write_text("[lanes.a]\n", encoding="utf-8")
    assert said.refresh() is True and said.fresh("shadow", ["one"]) == ("one",)
    assert confignotes.fingerprint(None) == confignotes.MISSING
    assert confignotes.fingerprint(tmp_path) == confignotes.UNREADABLE  # a folder cannot be read as a file


def test_newest_reads_the_last_config_notes_row():
    rows = [{"event": "config_notes", "mode": "run", "notes": ["a"]}, {"event": "tick"}, "junk",
            {"event": "config_notes", "mode": "shadow", "notes": ["b", "c"]},
            {"task": 1, "decision": "hold", "notes": ["not this"]}]
    assert confignotes.newest(rows) == ("b", "c")
    assert confignotes.newest(rows, "run") == ("a",)
    assert confignotes.newest([{"event": "config_notes", "notes": "broken"}]) == ()
    assert confignotes.newest([]) == ()


# -- the governor ---------------------------------------------------------------------------------


def test_config_notes_are_new_on_the_first_tick_only(root, clock):
    gov = overlapping(root, clock, queue(root, clock))
    results = []
    for _ in range(3):
        results.append(gov.tick("shadow"))
        clock.advance(seconds=60)
    assert results[0].config_notes_new == (DRIFT, OVERLAP)  # each once, though three tasks match both rules
    assert [result.config_notes_new for result in results[1:]] == [(), ()]
    assert all(result.config_notes == (DRIFT, OVERLAP) for result in results)  # what holds is still reported
    for result in results:
        assert DRIFT not in result.notes
        assert all(OVERLAP not in decision.notes for decision in result.decisions)


def test_per_task_notes_stay_with_the_task(root, clock):
    pueue = queue(root, clock, count=2)
    folder(root, "t2", resources=["ram_mb:lots"])  # this task's own file, with an entry that cannot be read
    gov = overlapping(root, clock, pueue)
    for _ in range(2):
        result = gov.tick("shadow")
        held = result.decision(2)
        assert any("ram_mb" in note and "RESOURCES.txt" in note for note in held.notes)  # said with the task, every tick
        assert all("ram_mb" not in note for note in result.config_notes if note != OVERLAP)
        clock.advance(seconds=60)


def test_notes_are_said_again_after_the_config_file_changes(root, clock):
    gov = overlapping(root, clock, queue(root, clock))
    assert gov.tick("shadow").config_notes_new == (DRIFT, OVERLAP)
    assert gov.tick("shadow").config_notes_new == ()
    (root / "trefoil.toml").write_text("[lanes.codex]\nmax_parallel = 2\n", encoding="utf-8")
    changed = gov.tick("shadow")
    note = confignotes.changed_note("trefoil.toml")
    assert "restart" in note
    assert changed.config_notes_new == (note, DRIFT, OVERLAP)  # the loaded config's notes, and why they are back
    assert gov.tick("shadow").config_notes_new == ()
    assert changed.decision(2).action == HOLD  # the loaded config still decides: one at a time


def test_a_note_that_appears_later_is_said_then(root, clock):
    pueue = FakePueue(clock)
    pueue.add(1, folder=folder(root, "plain", brief="Fix the parser.\n"), root=root)
    gov = governor(root, clock, pueue, table={"infer": RULES})
    assert gov.tick("shadow").config_notes_new == ()
    pueue.add(2, folder=folder(root, "both", brief=BRIEF), root=root)
    assert gov.tick("shadow").config_notes_new == (OVERLAP,)
    assert gov.tick("shadow").config_notes_new == ()


def test_tasks_outside_governed_groups_add_no_config_notes(root, clock):
    pueue = FakePueue(clock, groups={"agents": 2, "other": 2})
    pueue.add(1, group="other", folder=folder(root, "both", brief=BRIEF), root=root)
    gov = governor(root, clock, pueue, table={"infer": RULES})
    assert gov.tick("shadow").config_notes == ()


def test_no_governed_groups_is_a_config_note(root, clock):
    gov = governor(root, clock, FakePueue(clock), groups={"agents": "codex"})
    gov.settings = type(gov.settings)(**{**gov.settings.__dict__, "groups": {}})
    first, second = gov.tick("shadow"), gov.tick("shadow")
    assert any(note.startswith("no governed groups") for note in first.config_notes_new)
    assert second.config_notes_new == () and any(note.startswith("no governed groups") for note in second.config_notes)


# -- the decision log -----------------------------------------------------------------------------


def test_the_log_gets_one_row_per_config_load(root, clock):
    pueue = queue(root, clock)
    gov = overlapping(root, clock, pueue)
    for _ in range(3):
        gov.tick("shadow")
        clock.advance(seconds=60)
    rows = config_rows(root)
    assert [(row["mode"], row["notes"]) for row in rows] == [("shadow", [DRIFT, OVERLAP])]

    again = overlapping(root, clock, pueue)  # a restart that finds the same notes writes no second row
    again.tick("shadow")
    assert len(config_rows(root)) == 1

    pueue.groups["agents"]["parallel_tasks"] = 1
    clean = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 1}})  # the config was fixed
    clean.tick("shadow")
    clean.tick("shadow")
    assert [row["notes"] for row in config_rows(root)] == [[DRIFT, OVERLAP], []]  # the newest row is never stale


def test_nothing_is_written_without_notes_or_without_a_record(root, clock):
    pueue = FakePueue(clock)
    pueue.add(1, folder=folder(root, "plain", brief="Fix the parser.\n"), root=root)
    governor(root, clock, pueue).tick("shadow")
    assert config_rows(root) == []
    quiet = overlapping(root, clock, queue(root, clock), record=False)
    assert quiet.tick("shadow").config_notes_new == (DRIFT, OVERLAP)
    assert config_rows(root) == []


# -- the commands ---------------------------------------------------------------------------------

INFER = """
[[governor.infer]]
pattern = "(?i)engine"
resources = ["ram_mb:4000"]

[[governor.infer]]
pattern = "(?i)render"
resources = ["ram_mb:6000"]
"""


def infer_cli(root):
    (root / "trefoil.toml").write_text(CONFIG + INFER, encoding="utf-8")
    cli = Cli(root)
    cli.pueue.groups["agents"]["parallel_tasks"] = 5
    for task_id, name in ((1, "a"), (2, "b"), (3, "c")):
        add(cli, task_id, name, f"Open the engine and render the shot.\n{TIME_BOX}\n")
    return cli


def test_gov_shadow_prints_each_config_note_once_over_three_ticks(root):
    cli = infer_cli(root)
    code, out, err = cli("gov", "shadow", "--ticks", "3", "--interval", "60")
    assert code == 0, err
    assert out.count("shadow:") == 3
    assert out.count(f"  config note: {OVERLAP}") == 1
    assert out.count("  config note: group agents parallel is 5, lane codex cap is 2") == 1
    assert out.count("given more than once") == 1 and out.count("parallel is 5") == 1
    assert "      note: [governor.infer]" not in out  # no longer under each task


def test_gov_shadow_prints_the_notes_again_when_the_file_changes_mid_run(root):
    cli = infer_cli(root)
    plain_sleep = cli.sleep

    def edit_then_sleep(seconds):
        if len(cli.sleeps) == 1:  # between the second and the third tick
            (root / "trefoil.toml").write_text(CONFIG + INFER + "\n# edited\n", encoding="utf-8")
        plain_sleep(seconds)

    cli.sleep = edit_then_sleep
    code, out, err = cli("gov", "shadow", "--ticks", "3", "--interval", "60")
    assert code == 0, err
    assert out.count(f"  config note: {OVERLAP}") == 2
    assert out.count("  config note: trefoil.toml changed after it was loaded") == 1


def test_gov_explain_still_shows_the_config_note_for_the_task(root):
    cli = infer_cli(root)
    code, out, err = cli("gov", "explain", "2")
    assert code == 0, err
    assert f"config note: {OVERLAP}" in out


def test_the_json_report_keeps_a_config_notes_list(root):
    cli = infer_cli(root)
    assert cli("gov", "shadow", "--once")[0] == 0
    code, out, err = cli("report", "--json", "--no-deliver", "--all")
    assert code == 0, err
    data = json.loads(out)
    assert data["config_notes"] == ["group agents parallel is 5, lane codex cap is 2", OVERLAP]
    code, out, _ = cli("report", "--no-deliver", "--all")
    assert "given more than once" not in out  # the Markdown report is unchanged

