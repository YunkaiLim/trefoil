"""D74: after an upgrade, the checks that hold by default (owner_words, request_screen,
handoff_order, [entropy] check) note until the owner seals a request. A key the config sets
always wins. Everything runs against a fake queue; nothing is started, paused or killed."""

import json

from trefoil import entropy, ownerwords
from trefoil.governor import HOLD, RELEASE, governor_settings_from_table, load_governor_settings

from test_cli_gov import CONFIG, Cli
from test_cli_init import Run
from test_owner_words import REQUEST, brief, sealed
from test_wiring import TIME_BOX, LoggingPueue, on_clock, task_folder, wired, write_config

ALL = frozenset({*ownerwords.UNTIL_SEALED, ownerwords.ENTROPY_CHECK})
# the owner's words are not the first thing in this brief (handoff_order, D51)
LATE = f"# Upload retry\n\nOwner's request, verbatim: {REQUEST}\n\n## Goal\nRetry uploads.\n{TIME_BOX}\n"
OTHER = "Make the settings page load in under a second."


def owner_notes(decision):
    return [note for note in decision.notes if "owner-words [" in note or "handoff-order [" in note]


def upgrade_note(result):
    return [note for note in result.config_notes_new if "(D74)" in note]


def test_an_upgraded_config_without_the_keys_and_without_seals_notes_and_does_not_hold(root, clock):
    config = write_config(root, lanes='[lanes.codex]\nmax_parallel = 3\n\n[lanes.claude]\nmax_parallel = 3\n',
                          groups='agents = "codex"\nwriters = "claude"')
    assert load_governor_settings(config).unset_holds == ALL
    pueue = LoggingPueue(clock, {"agents": 3, "writers": 3})
    pueue.add(1, folder=task_folder(root, "unsealed", brief(), "medium"), root=root)
    pueue.add(2, group="writers", folder=task_folder(root, "lost", f"---\norigin: owner\n---\nRetry.\n{TIME_BOX}\n",
                                                     "medium"), root=root)
    pueue.add(3, folder=task_folder(root, "plain", f"Tidy the docs.\n{TIME_BOX}\n", "medium"), root=root)
    gov = wired(root, clock, pueue)
    first = gov.tick("shadow")
    for task_id, status in ((1, "unsealed"), (2, "missing")):
        decision = first.decision(task_id)
        assert not any("owner-words" in reason for reason in decision.reasons)
        [note] = owner_notes(decision)
        assert note.startswith(f"guard warning: owner-words [{status}]")
        assert "is not set in trefoil.toml and the owner has sealed no request yet" in note
    assert first.decision(1).action == RELEASE and first.decision(2).action == RELEASE
    [said] = upgrade_note(first)
    assert said.startswith("note until first seal: [governor] owner_words, [governor] request_screen, "
                           "[governor] handoff_order, [entropy] check are not set")
    assert upgrade_note(gov.tick("shadow")) == []  # a config note: once per config load


def test_the_handoff_order_notes_too_until_the_request_is_sealed(root, clock):
    write_config(root)
    pueue = LoggingPueue(clock)
    pueue.add(1, folder=task_folder(root, "late", LATE, "medium"), root=root)
    decision = wired(root, clock, pueue).tick("shadow").decision(1)
    assert decision.action == RELEASE
    assert any(note.startswith("guard warning: handoff-order [late]") and "notes until the first seal" in note
               for note in decision.notes)

    sealed(root, clock)
    held = wired(root, clock, pueue).tick("shadow").decision(1)
    assert held.action == HOLD and any(reason.startswith("handoff-order [late]") for reason in held.reasons)


def test_after_the_first_seal_a_sealed_request_holds_and_an_unsealed_one_still_notes(root, clock):
    write_config(root, lanes='[lanes.codex]\nmax_parallel = 3\n\n[lanes.claude]\nmax_parallel = 3\n',
                 groups='agents = "codex"\nwriters = "claude"')
    pueue = LoggingPueue(clock, {"agents": 3, "writers": 3})
    pueue.add(1, folder=task_folder(root, "changed", brief("Make the upload retry forever, then show the error."),
                                    "medium"), root=root)
    pueue.add(2, group="writers", folder=task_folder(root, "older", brief(OTHER, goal="Speed up the settings page."),
                                                                        "medium"), root=root)
    gov = wired(root, clock, pueue)
    before = gov.tick("shadow")
    assert before.decision(1).action == RELEASE and before.decision(2).action == RELEASE

    sealed(root, clock)  # the owner seals a first request
    clock.advance(seconds=30)
    after = gov.tick("shadow")
    changed, older = after.decision(1), after.decision(2)
    assert changed.action == HOLD
    assert any(reason.startswith("owner-words [drift]") and 'owner_words = "hold"' in reason
               for reason in changed.reasons)
    assert older.action == RELEASE  # its request is not one the owner sealed: it ran yesterday and still runs
    [note] = owner_notes(older)
    assert "owner-words [unsealed]" in note
    assert "holds only briefs whose owner request is sealed, and this one is not" in note
    [said] = upgrade_note(after)  # said once more: what the unset keys do has changed
    assert said.startswith("hold for sealed requests only: [governor] owner_words")


def test_an_explicit_setting_always_wins(root, clock):
    config = write_config(root, extra='[governor]\nowner_words = "hold"\nhandoff_order = "note"\n\n'
                                      '[entropy]\ncheck = "hold"\n')
    assert load_governor_settings(config).unset_holds == {"request_screen"}
    assert not entropy.load_settings(config).check_unset
    pueue = LoggingPueue(clock)
    pueue.add(1, folder=task_folder(root, "unsealed", brief(), "medium"), root=root)
    decision = wired(root, clock, pueue).tick("shadow").decision(1)
    assert decision.action == HOLD  # set to "hold": held although nothing is sealed yet
    assert any(reason.startswith("owner-words [unsealed]") for reason in decision.reasons)

    sealed(root, clock)
    pueue.add(2, folder=task_folder(root, "late", LATE, "medium"), root=root)
    late = wired(root, clock, pueue).tick("shadow").decision(2)
    assert not any("handoff-order" in reason for reason in late.reasons)  # set to "note": noted although sealed
    assert any(note.startswith("guard warning: handoff-order [late]") and "D74" not in note for note in late.notes)
    assert governor_settings_from_table({key: "off" for key in ownerwords.UNTIL_SEALED},
                                        config).unset_holds == frozenset()


def test_request_screen_notes_an_off_request_result_until_the_request_is_sealed(root, clock):
    config = write_config(root)
    pueue = LoggingPueue(clock)
    pueue.add(1, "Running", folder=task_folder(root, "upload", brief(), "medium"), started=clock(), root=root)
    pueue.add(2, folder=task_folder(root, "notes", f"Write the release notes.\n{TIME_BOX}\n", "medium"), deps=[1],
              root=root)
    gov = wired(root, clock, pueue, config)
    gov.tick("run")
    clock.advance(minutes=5)
    (root / "work" / "upload" / "REPORT.md").write_text("Request check: not met - one retry only.\n", encoding="utf-8")
    on_clock(clock, root / "work" / "upload" / "REPORT.md")  # written inside the run's own window (D76)
    pueue.finish(1)
    result = gov.tick("run")
    [outcome] = result.outcomes
    assert not outcome.off_request and result.decision(2).action == RELEASE
    assert any(note.startswith("Request check: not met") and "sealed no request yet" in note for note in outcome.notes)


def test_the_entropy_check_notes_an_unsealed_brief_until_its_request_is_sealed(tmp_path):
    from test_entropy import DRIFTED, REQUEST as WORDS, brief as entropy_brief, marks

    assert entropy.settings_from_table({}).check_unset
    assert not entropy.settings_from_table({"check": "hold"}).check_unset
    text = entropy_brief(DRIFTED)
    (tmp_path / entropy.CHECK_FILE).write_text(marks(text, lines=("C1: dropped", "C2: dropped", "C3: dropped")),
                                               encoding="utf-8")
    unset = entropy.settings_from_table({})
    action, reason = entropy.release_check(text, {}, tmp_path, "codex", entropy.Gate(unset))
    assert action == "warn" and "[entropy] check is not set in trefoil.toml" in reason
    sealed_gate = entropy.Gate(unset, sealed={ownerwords.fingerprint(WORDS): WORDS})
    assert entropy.release_check(text, {}, tmp_path, "codex", sealed_gate)[0] == "hold"
    explicit = entropy.Gate(entropy.settings_from_table({"check": "hold"}))
    assert entropy.release_check(text, {}, tmp_path, "codex", explicit)[0] == "hold"


def test_init_writes_the_keys_so_a_new_setup_holds_on_purpose(root):
    code, _, err = Run(root)("init", "--governor", "--map", "codex=codex")
    assert code == 0, err
    from trefoil.config import load_config

    config = load_config(root)
    assert load_governor_settings(config).unset_holds == frozenset()
    assert not entropy.load_settings(config).check_unset


def test_doctor_says_which_checks_note_until_the_first_seal(root):
    (root / "trefoil.toml").write_text(CONFIG, encoding="utf-8")
    cli = Cli(root)
    code, out, _ = cli("doctor")
    assert code == 0 and "  note: note until first seal: [governor] owner_words" in out
    ownerwords.seal(root / ".trefoil", REQUEST, at=cli.clock())
    out = cli("doctor")[1]
    assert "  note: hold for sealed requests only: [governor] owner_words" in out
    assert json.loads(cli("doctor", "--json")[1])["governor"]["notes"][0].startswith("hold for sealed requests only")
    explicit = ('\n[governor]\nowner_words = "hold"\nrequest_screen = "hold"\nhandoff_order = "hold"\n'
                '\n[entropy]\ncheck = "hold"\n')
    (root / "trefoil.toml").write_text(CONFIG + explicit, encoding="utf-8")
    assert "note:" not in cli("doctor")[1].split("Governor", 1)[1].split("\n\n", 1)[0]
