"""Releasing storage (REQUIREMENTS "v1.2 owner requirements" 1, CREW.md): versions of a work,
the owner's verdicts, and removal of rejected versions once another version is accepted.
Everything runs in a temporary project; no test removes anything outside it."""

import json
import os
from datetime import timedelta

import pytest

from trefoil import reclaim
from trefoil.cli import EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE
from trefoil.config import ConfigError, load_config
from trefoil.wiring import read_decision_log

from test_cli_gov import CONFIG, Cli
from test_wiring import TIME_BOX, LoggingPueue, task_folder, wired, write_config


def make(root, relative, size=10):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def project(root, extra=""):
    (root / "trefoil.toml").write_text(CONFIG + extra, encoding="utf-8")
    return load_config(root)


def two_versions(root, clock, config):
    """The owner's example: version 1 rejected, version 2 accepted."""
    make(root, "out/v1/a.bin", 1000)
    make(root, "out/v1/deep/b.bin", 500)
    make(root, "out/v2/a.bin", 700)
    reclaim.add_version(config.state_dir, root, "poster", ["out/v1"], at=clock(), lane="codex", model="m-1")
    reclaim.add_version(config.state_dir, root, "poster", ["out/v2"], at=clock(), lane="claude")
    reclaim.set_verdict(config.state_dir, "poster", 1, "rejected", at=clock(), why="too dark")
    reclaim.set_verdict(config.state_dir, "poster", 2, "accepted", at=clock())
    return reclaim.load(config.state_dir)


# -- the ledger ------------------------------------------------------------------------------------


def test_versions_are_numbered_per_work_and_keep_who_made_them(root, clock):
    config = project(root)
    make(root, "out/a.txt")
    make(root, "out/b.txt")
    first = reclaim.add_version(config.state_dir, root, "poster", ["out/a.txt"], at=clock(), lane="codex", model="m-1")
    second = reclaim.add_version(config.state_dir, root, "poster", [root / "out" / "b.txt"], at=clock())
    other = reclaim.add_version(config.state_dir, root, "logo", ["out/a.txt"], at=clock())
    assert (first.number, second.number, other.number) == (1, 2, 1)
    assert second.paths == ("out/b.txt",)  # stored relative to the project, whichever way it was given
    book = reclaim.load(config.state_dir)
    assert [item.name for item in book.versions()] == ["logo v1", "poster v1", "poster v2"]
    assert (book.get("poster", 1).lane, book.get("poster", 1).model) == ("codex", "m-1")
    assert book.get("poster").number == 2  # the latest by default


def test_the_same_try_recorded_twice_is_one_version(root, clock):
    config = project(root)
    make(root, "out/a.txt")
    first = reclaim.add_version(config.state_dir, root, "poster", ["out/a.txt"], at=clock(), task="7")
    again = reclaim.add_version(config.state_dir, root, "poster", ["out/a.txt"], at=clock(), task="7")
    assert (first.number, again.number) == (1, 1)
    assert len(reclaim.load(config.state_dir).versions("poster")) == 1


def test_a_version_needs_paths_that_exist(root, clock):
    config = project(root)
    with pytest.raises(reclaim.ReclaimError) as error:
        reclaim.add_version(config.state_dir, root, "poster", ["out/missing.txt"], at=clock())
    assert "no such path" in str(error.value)
    assert not (config.state_dir / reclaim.VERSIONS_FILE).exists()


def test_a_later_verdict_replaces_the_earlier_one_and_bad_lines_are_counted(root, clock):
    config = project(root)
    make(root, "out/a.txt")
    reclaim.add_version(config.state_dir, root, "poster", ["out/a.txt"], at=clock())
    reclaim.set_verdict(config.state_dir, "poster", None, "rejected", at=clock(), why="no")
    reclaim.set_verdict(config.state_dir, "poster", 1, "accepted", at=clock(), why="on second thought")
    with (config.state_dir / reclaim.VERSIONS_FILE).open("a", encoding="utf-8") as handle:
        handle.write("not json\n")
    book = reclaim.load(config.state_dir)
    assert (book.get("poster").verdict, book.get("poster").why) == ("accepted", "on second thought")
    assert book.unreadable == 1
    with pytest.raises(reclaim.ReclaimError):
        reclaim.set_verdict(config.state_dir, "poster", 9, "accepted", at=clock())


# -- what may be removed ---------------------------------------------------------------------------


def test_a_rejected_version_is_reclaimable_only_once_another_version_is_accepted(root, clock):
    config = project(root)
    make(root, "out/v1/a.bin", 1000)
    make(root, "out/v2/a.bin", 700)
    reclaim.add_version(config.state_dir, root, "poster", ["out/v1"], at=clock())
    reclaim.add_version(config.state_dir, root, "poster", ["out/v2"], at=clock())
    reclaim.set_verdict(config.state_dir, "poster", 1, "rejected", at=clock())
    settings = reclaim.load_settings(config)
    assert reclaim.plan(reclaim.load(config.state_dir), settings, config).items == ()  # nothing accepted yet

    reclaim.set_verdict(config.state_dir, "poster", 2, "accepted", at=clock())
    found = reclaim.plan(reclaim.load(config.state_dir), settings, config)
    [item] = found.removable
    assert (item.work, item.number, item.path, item.size) == ("poster", 1, (root / "out" / "v1").resolve(), 1000)
    assert found.skipped == ()


def test_a_version_without_a_verdict_and_the_accepted_one_are_never_listed(root, clock):
    config = project(root)
    book = two_versions(root, clock, config)
    make(root, "out/v3/a.bin")
    reclaim.add_version(config.state_dir, root, "poster", ["out/v3"], at=clock())
    found = reclaim.plan(reclaim.load(config.state_dir), reclaim.load_settings(config), config)
    assert [item.number for item in found.items] == [1]
    assert [item.number for item in book.reclaimable()] == [1]


def test_paths_that_must_never_go_are_kept_with_the_reason(root, clock, tmp_path_factory):
    config = project(root, '\n[reclaim]\nprotect = ["*.psd", "keep/**"]\n')
    outside = tmp_path_factory.mktemp("elsewhere") / "big.bin"
    outside.write_bytes(b"x" * 10)
    make(root, "shared/model.bin")
    make(root, "out/source.psd")
    make(root, "keep/notes.txt")
    make(root, "repo/.git/HEAD")
    make(root, "out/v1.bin")
    make(root, "out/v2.bin")
    (config.state_dir).mkdir(exist_ok=True)
    make(root, ".trefoil/cache.bin")
    rejected = ["shared/model.bin", "out/source.psd", "keep/notes.txt", "repo", ".", "trefoil.toml",
                ".trefoil/cache.bin", os.fspath(outside), "out", "out/v1.bin"]
    reclaim.add_version(config.state_dir, root, "poster", rejected, at=clock())
    reclaim.add_version(config.state_dir, root, "poster", ["out/v2.bin", "shared/model.bin"], at=clock())
    reclaim.set_verdict(config.state_dir, "poster", 1, "rejected", at=clock())
    reclaim.set_verdict(config.state_dir, "poster", 2, "accepted", at=clock())

    found = reclaim.plan(reclaim.load(config.state_dir), reclaim.load_settings(config), config)
    reasons = {os.path.relpath(item.path, root.resolve()).replace(os.sep, "/"): item.reason for item in found.skipped
               if item.path != outside.resolve()}
    assert "shared with poster v2" in reasons["shared/model.bin"]
    assert "protect (*.psd)" in reasons["out/source.psd"]
    assert "protect (keep/**)" in reasons["keep/notes.txt"]
    assert ".git" in reasons["repo"]
    assert "project root" in reasons["."]
    assert "configuration file" in reasons["trefoil.toml"]
    assert "state directory" in reasons[".trefoil/cache.bin"]
    assert "shared with poster v2" in reasons["out"]  # the folder holds the accepted version's file
    assert [item.reason for item in found.skipped if item.path == outside.resolve()] == ["outside [reclaim] roots"]
    assert [item.path.name for item in found.removable] == ["v1.bin"]


@pytest.mark.skipif(os.name == "nt", reason="creating links needs a privilege on Windows")
def test_links_are_neither_followed_nor_removed(root, clock, tmp_path_factory):
    config = project(root)
    target = tmp_path_factory.mktemp("target")
    (target / "precious.txt").write_text("keep me\n", encoding="utf-8")
    (root / "out").mkdir()
    os.symlink(target, root / "out" / "link")
    make(root, "out/v1/a.bin", 100)
    os.symlink(target, root / "out" / "v1" / "inner")
    make(root, "out/v2.bin")
    reclaim.add_version(config.state_dir, root, "poster", ["out/link", "out/v1", "out/link/precious.txt"], at=clock())
    reclaim.add_version(config.state_dir, root, "poster", ["out/v2.bin"], at=clock())
    reclaim.set_verdict(config.state_dir, "poster", 1, "rejected", at=clock())
    reclaim.set_verdict(config.state_dir, "poster", 2, "accepted", at=clock())
    settings = reclaim.load_settings(config)
    found = reclaim.plan(reclaim.load(config.state_dir), settings, config)
    assert sorted(item.path.name for item in found.skipped) == ["link", "precious.txt"]
    result = reclaim.apply(found, settings, config, at=clock())
    assert result.failures == ()
    assert not (root / "out" / "v1").exists()  # the folder went, with the link inside it
    assert (target / "precious.txt").read_text(encoding="utf-8") == "keep me\n"  # what the link pointed at did not


# -- removing --------------------------------------------------------------------------------------


def test_apply_deletes_only_the_rejected_version_and_records_it(root, clock):
    config = project(root)
    book = two_versions(root, clock, config)
    settings = reclaim.load_settings(config)
    result = reclaim.apply(reclaim.plan(book, settings, config), settings, config, at=clock())
    assert (result.freed, result.trashed, result.failures) == (1500, 0, ())
    assert not (root / "out" / "v1").exists()
    assert (root / "out" / "v2" / "a.bin").exists()
    after = reclaim.load(config.state_dir)
    assert after.get("poster", 1).reclaimed_at and not after.get("poster", 2).reclaimed_at
    assert reclaim.plan(after, settings, config).items == ()  # nothing left to remove
    rows = [json.loads(line) for line in (config.state_dir / reclaim.VERSIONS_FILE).read_text("utf-8").splitlines()]
    assert rows[-1]["event"] == "reclaimed" and rows[-1]["bytes"] == 1500 and rows[-1]["action"] == "delete"


def test_apply_checks_again_and_leaves_a_version_whose_verdict_changed(root, clock):
    config = project(root)
    book = two_versions(root, clock, config)
    settings = reclaim.load_settings(config)
    found = reclaim.plan(book, settings, config)
    reclaim.set_verdict(config.state_dir, "poster", 1, "accepted", at=clock(), why="I prefer it after all")
    result = reclaim.apply(found, settings, config, at=clock())
    assert result.freed == 0 and "no longer reclaimable" in result.failures[0].detail
    assert (root / "out" / "v1" / "a.bin").exists()


def test_trash_moves_instead_of_deleting_and_purge_waits_for_the_days(root, clock):
    config = project(root, "\n[reclaim]\ntrash_days = 3\n")
    book = two_versions(root, clock, config)
    settings = reclaim.load_settings(config)
    result = reclaim.apply(reclaim.plan(book, settings, config), settings, config, at=clock(), action=reclaim.TRASH)
    assert (result.freed, result.trashed) == (0, 1500)
    assert not (root / "out" / "v1").exists()
    [moved] = [entry.detail for entry in result.removals]
    assert os.path.isfile(os.path.join(moved, "deep", "b.bin"))
    assert settings.trash_dir in [parent for parent in reclaim.Path(moved).parents]

    clock.advance(days=2)
    assert reclaim.purge_trash(settings, clock()) == (0, 0)
    clock.advance(days=2)
    assert reclaim.purge_trash(settings, clock()) == (1500, 1)
    assert not os.path.exists(moved)


def test_purge_touches_only_batches_it_named(root, clock):
    config = project(root)
    settings = reclaim.load_settings(config)
    stray = settings.trash_dir / "my-own-folder"
    stray.mkdir(parents=True)
    (stray / "file.txt").write_text("mine\n", encoding="utf-8")
    assert reclaim.purge_trash(settings, clock() + timedelta(days=400), everything=True) == (0, 0)
    assert (stray / "file.txt").exists()


def test_reclaim_settings_are_validated(root):
    (root / "trefoil.toml").write_text(CONFIG + '\n[reclaim]\non_accept = "burn"\nconfirm = "maybe"\nspeed = 3\n',
                                       encoding="utf-8")
    with pytest.raises(ConfigError) as error:
        reclaim.load_settings(load_config(root))
    text = " ".join(error.value.problems)
    assert "on_accept" in text and "confirm" in text and "unknown key: speed" in text


# -- the commands ----------------------------------------------------------------------------------


@pytest.fixture
def cli(root):
    (root / "trefoil.toml").write_text(CONFIG, encoding="utf-8")
    return Cli(root)


def example(cli):
    make(cli.root, "out/v1/a.bin", 1000)
    make(cli.root, "out/v2/a.bin", 700)
    assert cli("version", "add", "poster", "out/v1", "--lane", "codex")[0] == EXIT_OK
    assert cli("version", "add", "poster", "out/v2", "--lane", "claude")[0] == EXIT_OK
    assert cli("version", "reject", "poster", "1", "--why", "too dark")[0] == EXIT_OK


def test_accepting_lists_what_can_go_and_removes_nothing_by_default(cli):
    example(cli)
    code, out, err = cli("version", "accept", "poster")
    assert code == EXIT_OK
    assert "poster v2: accepted" in out
    assert "Reclaimable: 1000 B in 1 path(s)" in out
    assert "Nothing was removed" in out and "trefoil reclaim --work" in out
    assert (cli.root / "out" / "v1" / "a.bin").exists()

    code, out, err = cli("version", "list", "poster")
    assert "poster v1 by codex: rejected, reclaimable (too dark)" in out
    assert "poster v2 by claude: accepted" in out
    code, out, err = cli("version", "list", "--json")
    data = json.loads(out)
    assert [(item["version"], item["reclaimable"]) for item in data["versions"]] == [(1, True), (2, False)]


def test_reclaim_without_a_flag_only_lists(cli):
    example(cli)
    cli("version", "accept", "poster")
    code, out, err = cli("reclaim")
    assert code == EXIT_OK and "poster v1" in out and "Nothing was removed" in out
    code, out, err = cli("reclaim", "--json")
    assert json.loads(out)["bytes"] == 1000
    assert (cli.root / "out" / "v1" / "a.bin").exists()
    assert cli.prompts == []


def test_apply_is_refused_without_a_person_at_the_terminal(cli):
    example(cli)
    cli("version", "accept", "poster")
    code, out, err = cli("reclaim", "--apply")
    assert code == EXIT_USAGE
    assert "interactive terminal" in err and "nothing was removed" in err
    assert (cli.root / "out" / "v1" / "a.bin").exists()
    assert cli.prompts == []


def test_apply_deletes_after_the_owner_types_the_one_time_code(cli):
    example(cli)
    cli("version", "accept", "poster")
    cli.terminal = True
    cli.typing = lambda prompt: "remove 000000"  # a guess, not the code on the screen
    code, out, err = cli("reclaim", "--apply")
    assert code == EXIT_USAGE and "did not match" in err
    assert (cli.root / "out" / "v1" / "a.bin").exists()

    cli.typing = lambda prompt: prompt.split("To confirm, type: ")[1].splitlines()[0]
    code, out, err = cli("reclaim", "--apply")
    assert code == EXIT_OK and "freed 1000 B" in out
    assert "Delete for good: 1 path(s), 1000 B." in cli.prompts[-1]
    assert not (cli.root / "out" / "v1").exists()
    assert (cli.root / "out" / "v2" / "a.bin").exists()
    code, out, err = cli("reclaim")
    assert "Nothing to reclaim" in out
    code, out, err = cli("version", "list")
    assert "rejected, reclaimed" in out


def test_trash_and_purge_from_the_command_line(cli):
    example(cli)
    cli("version", "accept", "poster")
    cli.terminal = True
    cli.typing = lambda prompt: prompt.split("To confirm, type: ")[1].splitlines()[0]
    code, out, err = cli("reclaim", "--trash")
    assert code == EXIT_OK and "moved 1000 B" in out and "still takes space" in out
    assert not (cli.root / "out" / "v1").exists()
    cli.clock.advance(days=8)
    code, out, err = cli("reclaim", "--purge")
    assert code == EXIT_OK and "purged 1 trash batch(es), 1000 B freed" in out


def test_on_accept_delete_removes_at_once_only_where_the_owner_opted_out_of_the_code(root):
    (root / "trefoil.toml").write_text(CONFIG + '\n[reclaim]\non_accept = "delete"\n', encoding="utf-8")
    cli = Cli(root)
    example(cli)
    code, out, err = cli("version", "accept", "poster")  # no one at the terminal: the verdict stands, the files too
    assert code == EXIT_USAGE and "poster v2: accepted" in out and "interactive terminal" in err
    assert (root / "out" / "v1" / "a.bin").exists()

    (root / "trefoil.toml").write_text(CONFIG + '\n[reclaim]\non_accept = "delete"\nconfirm = "none"\n', encoding="utf-8")
    code, out, err = cli("version", "accept", "poster")
    assert code == EXIT_OK and "freed 1000 B" in out
    assert not (root / "out" / "v1").exists() and (root / "out" / "v2" / "a.bin").exists()


def test_command_problems_are_printed_not_raised(cli):
    code, out, err = cli("version", "add", "poster", "nowhere/at/all")
    assert code == EXIT_USAGE and "no such path" in err
    code, out, err = cli("version", "accept", "poster")
    assert code == EXIT_USAGE and "no version of 'poster'" in err
    code, out, err = cli("version", "list")
    assert code == EXIT_OK and "No version is recorded yet" in out


def test_a_failed_removal_is_reported_and_the_rest_goes_on(cli, monkeypatch):
    example(cli)
    make(cli.root, "out/v1b.bin", 5)
    cli("version", "add", "poster", "out/v1b.bin")
    cli("version", "reject", "poster", "3")
    cli("version", "accept", "poster", "2")
    cli.terminal = True
    cli.typing = lambda prompt: prompt.split("To confirm, type: ")[1].splitlines()[0]
    real = reclaim.shutil.rmtree

    def stuck(path, *args, **kwargs):
        raise PermissionError("in use")

    monkeypatch.setattr(reclaim.shutil, "rmtree", stuck)
    code, out, err = cli("reclaim", "--apply")
    monkeypatch.setattr(reclaim.shutil, "rmtree", real)
    assert code == EXIT_PROBLEMS
    assert "not removed" in err and "PermissionError" in err
    assert "freed 5 B" in out
    assert (cli.root / "out" / "v1").exists() and not (cli.root / "out" / "v1b.bin").exists()


# -- governed tasks --------------------------------------------------------------------------------


@pytest.fixture
def pueue(clock):
    return LoggingPueue(clock)


def test_a_governed_task_that_lists_its_outputs_becomes_a_version(root, clock, pueue):
    config = write_config(root)
    folder = task_folder(root, "poster", f"Make the poster.\n{TIME_BOX}\n", "low", files=("RESULT.md",))
    make(root, "work/poster/render.bin", 300)
    pueue.add(1, "Running", folder=folder, started=clock(), root=root)
    gov = wired(root, clock, pueue, config)
    gov.tick("run")
    listing = root / "work" / "poster" / reclaim.OUTPUTS_FILE
    listing.write_text("# what this run made\nrender.bin\n", encoding="utf-8")
    stamp = (clock() + timedelta(seconds=30)).timestamp()
    os.utime(listing, (stamp, stamp))
    clock.advance(minutes=1)
    pueue.finish(1)
    clock.advance(minutes=1)
    [outcome] = gov.tick("run").outcomes
    assert any(note.startswith("recorded as work/poster v1 (1 path)") for note in outcome.notes)
    [version] = reclaim.load(config.state_dir).versions()
    assert (version.work, version.paths, version.lane, version.task) == ("work/poster", ("work/poster/render.bin",),
                                                                        "codex", "1")
    rows = [row for row in read_decision_log(root / ".trefoil" / "governor.jsonl") if row.get("event") == "outcome"]
    assert any("recorded as work/poster v1" in note for note in rows[-1]["notes"])


def test_an_old_outputs_file_and_shadow_mode_record_nothing(root, clock, pueue):
    config = write_config(root)
    folder = task_folder(root, "poster", f"Make the poster.\n{TIME_BOX}\n", "low", files=("RESULT.md",))
    make(root, "work/poster/render.bin", 300)
    listing = root / "work" / "poster" / reclaim.OUTPUTS_FILE
    listing.write_text("render.bin\n", encoding="utf-8")
    stamp = (clock() - timedelta(days=2)).timestamp()
    os.utime(listing, (stamp, stamp))
    pueue.add(1, "Running", folder=folder, started=clock(), root=root)
    gov = wired(root, clock, pueue, config)
    gov.tick("run")
    clock.advance(minutes=1)
    pueue.finish(1)
    clock.advance(minutes=1)
    [outcome] = gov.tick("run").outcomes
    assert not any("recorded as" in note for note in outcome.notes)  # left over from an earlier run
    assert reclaim.load(config.state_dir).versions() == ()

    fresh = (clock() + timedelta(minutes=5)).timestamp()
    os.utime(listing, (fresh, fresh))
    pueue.add(2, "Running", folder=folder, started=clock(), root=root)
    gov.tick("shadow")
    clock.advance(minutes=1)
    pueue.finish(2)
    clock.advance(minutes=1)
    gov.tick("shadow")
    assert reclaim.load(config.state_dir).versions() == ()  # shadow mode writes no record
