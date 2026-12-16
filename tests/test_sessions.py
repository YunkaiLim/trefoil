"""Daily compaction of the vendor CLIs' session histories (REQUIREMENTS v1.5, SESSIONS.md).

Everything runs in a temporary home built from the synthetic transcripts in
``tests/fixtures/transcripts`` and invented Antigravity bytes; no test reads a real session
log or touches anything outside ``tmp_path``."""

import gzip
import hashlib
import os
import shutil
from datetime import timedelta
from pathlib import Path

import pytest

from trefoil import sessions
from trefoil.cli import EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE
from trefoil.config import ConfigError
from trefoil.crystallizer.transcripts import read_sessions

from test_cli_gov import CONFIG, Cli

FIXTURES = Path(__file__).parent / "fixtures" / "transcripts"


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def fake_home(base, clock, days_old=30):
    """The three tools' folders as public docs describe them, with old, recent and live files."""
    home = base / "home"
    claude = home / ".claude" / "projects" / "-fixture-project"
    codex = home / ".codex" / "sessions" / "2025" / "12" / "01"
    conversations = home / ".gemini" / "antigravity" / "conversations"
    brain = home / ".gemini" / "antigravity" / "brain" / "conv-1"
    for folder in (claude, codex, conversations, brain):
        folder.mkdir(parents=True)
    files = {
        "alpha": claude / "alpha-session.jsonl",
        "bravo": claude / "bravo-session.jsonl",
        "charlie": claude / "charlie-session.jsonl",
        "delta": codex / "rollout-2025-12-01T10-00-00-delta.jsonl",
        "echo": codex / "rollout-2025-12-01T11-00-00-echo.jsonl",
    }
    for name, path in files.items():
        shutil.copyfile(FIXTURES / ("claude" if path.parent == claude else "codex") / f"{name}.jsonl", path)
    files["conv"] = conversations / "conv-1.pb"
    files["conv"].write_bytes(bytes(range(256)) * 40)  # invented, opaque
    files["plan"] = brain / "implementation_plan.md"
    files["plan"].write_text("# Plan\n\nInvented artifact.\n" * 50, encoding="utf-8")
    (codex.parent.parent.parent.parent / "history.jsonl").write_text('{"text": "live index"}\n', encoding="utf-8")
    old = (clock() - timedelta(days=days_old)).timestamp()
    for path in files.values():
        os.utime(path, (old, old))
    young = (clock() - timedelta(days=2)).timestamp()
    os.utime(files["charlie"], (young, young))  # quiet for two days: kept as it is
    live = (clock() - timedelta(minutes=5)).timestamp()
    os.utime(files["echo"], (live, live))  # written five minutes ago: a running session
    return home, files


def table(home, archive, **top):
    vendors = {
        "claude": {"paths": [str(home / ".claude" / "projects")]},
        "codex": {"paths": [str(home / ".codex" / "sessions")]},
        "antigravity": {"paths": [str(home / ".gemini" / "antigravity" / "conversations"),
                                  str(home / ".gemini" / "antigravity" / "brain")]},
    }
    return {"archive_dir": str(archive), **vendors, **top}


@pytest.fixture
def setup(tmp_path, clock):
    home, files = fake_home(tmp_path, clock)
    archive = tmp_path / "archive"

    def settings(**top):
        return sessions.settings_from_table(table(home, archive, **top), tmp_path)

    return home, files, archive, settings


# -- settings ------------------------------------------------------------------------------------------


def test_defaults_copy_and_never_move_antigravity(tmp_path):
    settings = sessions.settings_from_table({}, tmp_path)
    assert settings.mode == "copy" and settings.keep_days == 14 and settings.format == "gzip"
    assert settings.vendor("claude").paths[0] == Path("~/.claude/projects").expanduser()
    assert settings.vendor("codex").patterns == ("rollout-*.jsonl",)
    assert settings.vendor("antigravity").allow_move is False
    assert settings.vendor("claude").allow_move is True


@pytest.mark.parametrize("bad, words", [
    ({"mode": "zip"}, "mode must be one of"),
    ({"keep_days": -1}, "keep_days"),
    ({"idle_minutes": 1}, "idle_minutes"),
    ({"format": "zip"}, "format"),
    ({"at": "25:00"}, "time of day"),
    ({"claude": {"patterns": ["*"]}}, "bare *"),
    ({"codex": {"patterns": ["../*.jsonl"]}}, "not paths"),
    ({"antigravity": {"allow_move": "yes"}}, "allow_move must be true or false"),
    ({"surprise": 1}, "unknown key: surprise"),
])
def test_bad_settings_are_named(tmp_path, bad, words):
    with pytest.raises(ConfigError) as caught:
        sessions.settings_from_table(bad, tmp_path)
    assert any(words in problem for problem in caught.value.problems)


# -- plan ------------------------------------------------------------------------------------------------


def test_plan_sorts_files_by_age_and_changes_nothing(setup, clock):
    home, files, archive, settings = setup
    before = {name: (sha(path), path.stat().st_mtime) for name, path in files.items()}
    found = sessions.plan(settings(), clock())
    states = {item.path.name: item.state for item in found.items}
    assert states["alpha-session.jsonl"] == "new"
    assert states["charlie-session.jsonl"] == "young"
    assert states["rollout-2025-12-01T11-00-00-echo.jsonl"] == "active"
    assert states["conv-1.pb"] == "new" and states["implementation_plan.md"] == "new"
    assert "history.jsonl" not in states  # Codex's live global index is never a candidate
    assert not archive.exists()
    assert {name: (sha(path), path.stat().st_mtime) for name, path in files.items()} == before


def test_links_are_not_followed_and_the_archive_inside_a_vendor_folder_is_skipped(tmp_path, clock):
    home, files = fake_home(tmp_path, clock)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.jsonl").write_text("{}\n", encoding="utf-8")
    projects = home / ".claude" / "projects"
    try:
        (projects / "linked").symlink_to(outside, target_is_directory=True)
        (projects / "-fixture-project" / "link.jsonl").symlink_to(outside / "secret.jsonl")
    except (OSError, NotImplementedError):
        pytest.skip("this system cannot make links")
    archive = projects / "archive-inside"
    settings = sessions.settings_from_table(table(home, archive), tmp_path)
    sessions.compact(settings, sessions.plan(settings, clock()), clock())
    names = [item.path.name for item in sessions.plan(settings, clock()).items]
    assert "secret.jsonl" not in names and "link.jsonl" not in names
    assert not any("archive-inside" in str(item.path) for item in sessions.plan(settings, clock()).items)


# -- copy mode -------------------------------------------------------------------------------------------


def test_copy_mode_archives_verified_copies_and_leaves_originals_alone(setup, clock):
    home, files, archive, settings = setup
    before = {name: (sha(path), path.stat().st_mtime) for name, path in files.items()}
    config = settings()
    outcome = sessions.compact(config, sessions.plan(config, clock()), clock())
    assert len(outcome.copied) == 5  # alpha, bravo, delta, conv, plan; charlie young, echo live
    assert outcome.moved == [] and outcome.freed == 0 and not outcome.skipped
    assert outcome.packed_bytes < outcome.original_bytes
    assert {name: (sha(path), path.stat().st_mtime) for name, path in files.items()} == before
    index = sessions.load_index(config)
    for name in ("alpha", "bravo", "delta", "conv", "plan"):
        entry = index[str(files[name])]
        assert entry.action == "copied" and entry.sha256 == before[name][0]
        with gzip.open(archive / entry.archive, "rb") as handle:
            assert handle.read() == files[name].read_bytes()
    assert sessions.last_run(config) == clock()


def test_a_second_run_copies_nothing_new_and_a_grown_session_is_copied_again(setup, clock):
    home, files, archive, settings = setup
    config = settings()
    sessions.compact(config, sessions.plan(config, clock()), clock())
    clock.advance(days=1)
    assert sessions.compact(config, sessions.plan(config, clock()), clock()).copied == []
    with files["alpha"].open("a", encoding="utf-8") as handle:  # the owner resumed it
        handle.write('{"type": "user", "message": {"role": "user", "content": "more"}}\n')
    old = (clock() - timedelta(days=20)).timestamp()
    os.utime(files["alpha"], (old, old))
    again = sessions.compact(config, sessions.plan(config, clock()), clock())
    assert [item.path for item in again.copied] == [files["alpha"]]
    entry = sessions.load_index(config)[str(files["alpha"])]
    assert entry.sha256 == sha(files["alpha"])


def test_digests_name_the_session_without_its_secrets(setup, clock):
    home, files, archive, settings = setup
    config = settings()
    outcome = sessions.compact(config, sessions.plan(config, clock()), clock())
    assert outcome.digests == 3  # two Claude Code sessions, one Codex; Antigravity gets none
    claude = (archive / "digests" / "claude.jsonl").read_text(encoding="utf-8")
    codex = (archive / "digests" / "codex.jsonl").read_text(encoding="utf-8")
    assert "fixture-claude-bravo" in claude and "sync the branch" in claude
    assert "git fetch origin" in claude
    assert "fixture-codex-delta" in codex
    assert not (archive / "digests" / "antigravity.jsonl").exists()
    for secret in ("correct-horse-fixture", "AKIAIOSFODNN7EXAMPLE"):
        assert secret not in claude


def test_xz_format_reads_back(setup, clock):
    home, files, archive, settings = setup
    config = settings(format="xz")
    sessions.compact(config, sessions.plan(config, clock()), clock())
    entry = sessions.load_index(config)[str(files["bravo"])]
    assert entry.archive.endswith(".jsonl.xz")
    with sessions.open_any(archive / entry.archive) as handle:
        assert handle.read() == files["bravo"].read_bytes()


def test_plan_mode_changes_nothing(setup, clock):
    home, files, archive, settings = setup
    config = settings(mode="plan")
    assert sessions.compact(config, sessions.plan(config, clock()), clock()).copied == []
    assert not archive.exists()


# -- move mode and restore -------------------------------------------------------------------------------


def test_move_frees_claude_and_codex_but_keeps_antigravity_originals(setup, clock):
    home, files, archive, settings = setup
    before = {name: sha(path) for name, path in files.items()}
    config = settings(mode="move")
    outcome = sessions.compact(config, sessions.plan(config, clock()), clock())
    assert sorted(item.path.name for item in outcome.moved) == [
        "alpha-session.jsonl", "bravo-session.jsonl", "rollout-2025-12-01T10-00-00-delta.jsonl"]
    assert outcome.freed == sum(len(FIXTURES.joinpath(v, f"{n}.jsonl").read_bytes())
                                for v, n in (("claude", "alpha"), ("claude", "bravo"), ("codex", "delta")))
    for name in ("alpha", "bravo", "delta"):
        assert not files[name].exists()
    for name in ("charlie", "echo", "conv", "plan"):  # young, live, and Antigravity's
        assert sha(files[name]) == before[name]


def test_antigravity_moves_only_when_the_owner_allows_it(tmp_path, clock):
    home, files = fake_home(tmp_path, clock)
    data = table(home, tmp_path / "archive", mode="move")
    data["antigravity"]["allow_move"] = True
    config = sessions.settings_from_table(data, tmp_path)
    sessions.compact(config, sessions.plan(config, clock()), clock())
    assert not files["conv"].exists() and not files["plan"].exists()


def test_restore_puts_the_exact_bytes_back_with_a_fresh_time(setup, clock):
    home, files, archive, settings = setup
    before = {name: sha(path) for name, path in files.items()}
    config = settings(mode="move")
    sessions.compact(config, sessions.plan(config, clock()), clock())
    clock.advance(days=3)
    result = sessions.restore(config, clock(), vendors=["claude"])
    assert sorted(Path(entry.source).name for entry in result.restored) == ["alpha-session.jsonl", "bravo-session.jsonl"]
    assert sha(files["alpha"]) == before["alpha"] and sha(files["bravo"]) == before["bravo"]
    assert not files["delta"].exists()  # only what was asked for
    assert files["alpha"].stat().st_mtime > (clock() - timedelta(days=1)).timestamp()
    # restored on purpose: the next run neither copies nor moves it again
    states = {item.path.name: item.state for item in sessions.plan(config, clock()).items}
    assert states["alpha-session.jsonl"] in {"restored", "young", "active"}
    assert files["alpha"] not in [i.path for i in sessions.compact(config, sessions.plan(config, clock()), clock()).moved]
    assert files["alpha"].exists()


def test_restore_can_keep_the_old_time(setup, clock):
    home, files, archive, settings = setup
    old = files["delta"].stat().st_mtime
    config = settings(mode="move")
    sessions.compact(config, sessions.plan(config, clock()), clock())
    sessions.restore(config, clock(), sources=[str(files["delta"])], keep_time=True)
    assert files["delta"].stat().st_mtime == old


def test_restore_never_overwrites_a_different_file(setup, clock):
    home, files, archive, settings = setup
    config = settings(mode="move")
    sessions.compact(config, sessions.plan(config, clock()), clock())
    files["alpha"].write_text("a new session the tool wrote here\n", encoding="utf-8")
    result = sessions.restore(config, clock(), sources=[str(files["alpha"])])
    assert result.restored == [] and "different file" in result.skipped[0][1]
    assert files["alpha"].read_text(encoding="utf-8") == "a new session the tool wrote here\n"
    # and the moved original's copy is not overwritten by the newcomer
    old = (clock() - timedelta(days=30)).timestamp()
    os.utime(files["alpha"], (old, old))
    states = {item.path: item.state for item in sessions.plan(config, clock()).items}
    assert states[files["alpha"]] == "clash"
    sessions.compact(config, sessions.plan(config, clock()), clock())
    entry = sessions.load_index(config)[str(files["alpha"])]
    with gzip.open(archive / entry.archive, "rb") as handle:
        assert handle.read() == (FIXTURES / "claude" / "alpha.jsonl").read_bytes()


def test_a_file_that_changes_after_its_copy_is_kept(setup, clock, monkeypatch):
    home, files, archive, settings = setup
    config = settings(mode="move", claude={"paths": [str(home / ".claude" / "projects")]})
    real_copy = sessions._copy

    def copy_then_append(settings_, item, now):
        entry = real_copy(settings_, item, now)
        if item.path == files["bravo"]:
            with item.path.open("a", encoding="utf-8") as handle:
                handle.write("{}\n")
        return entry

    monkeypatch.setattr(sessions, "_copy", copy_then_append)
    outcome = sessions.compact(config, sessions.plan(config, clock()), clock())
    assert files["bravo"].exists()
    assert any(item.path == files["bravo"] and "changed after it was copied" in why for item, why in outcome.skipped)
    assert sessions.load_index(config)[str(files["bravo"])].action == "kept"


def test_a_damaged_copy_keeps_the_original(setup, clock):
    home, files, archive, settings = setup
    sessions.compact(settings(), sessions.plan(settings(), clock()), clock())  # copy mode first
    entry = sessions.load_index(settings())[str(files["alpha"])]
    (archive / entry.archive).write_bytes(b"not gzip at all")
    config = settings(mode="move")
    outcome = sessions.compact(config, sessions.plan(config, clock()), clock())
    assert files["alpha"].exists()
    assert any(item.path == files["alpha"] and "does not read back" in why for item, why in outcome.skipped)


def test_one_run_at_a_time(setup, clock):
    home, files, archive, settings = setup
    config = settings()
    archive.mkdir()
    (archive / sessions.LOCK_FILE).write_text(clock().isoformat(), encoding="utf-8")
    with pytest.raises(sessions.SessionsError):
        sessions.compact(config, sessions.plan(config, clock()), clock())
    clock.advance(hours=7)  # a lock left behind by a run that died
    assert sessions.compact(config, sessions.plan(config, clock()), clock()).copied
    assert not (archive / sessions.LOCK_FILE).exists()


# -- the crystallizer still reads every session -------------------------------------------------------


def test_mining_reads_archived_copies_and_counts_each_session_once(setup, clock):
    home, files, archive, settings = setup
    projects, codex = home / ".claude" / "projects", home / ".codex" / "sessions"
    before, _ = read_sessions([projects, codex])
    config = settings()
    sessions.compact(config, sessions.plan(config, clock()), clock())
    both, notes = read_sessions([projects, codex, archive / "claude", archive / "codex"])
    assert sorted(s.session_id for s in both) == sorted(s.session_id for s in before)
    assert any("counted once" in note for note in notes)
    sessions.compact(settings(mode="move"), sessions.plan(settings(mode="move"), clock()), clock())
    after, _ = read_sessions([projects, codex, archive / "claude", archive / "codex"])
    assert sorted(s.session_id for s in after) == sorted(s.session_id for s in before)


# -- the commands -------------------------------------------------------------------------------------------


@pytest.fixture
def cli(root, tmp_path, clock):
    home, files = fake_home(tmp_path, clock)
    archive = tmp_path / "archive"
    lines = [CONFIG, "[sessions]", f'archive_dir = "{archive.as_posix()}"']
    for name, paths in (("claude", [home / ".claude" / "projects"]), ("codex", [home / ".codex" / "sessions"]),
                        ("antigravity", [home / ".gemini" / "antigravity" / "conversations"])):
        lines += [f"[sessions.{name}]", "paths = [" + ", ".join(f'"{p.as_posix()}"' for p in paths) + "]"]
    # never the real home: the crystallizer reads only the fake one
    lines += ["[crystallizer]", f'transcripts = ["{(home / ".claude" / "projects").as_posix()}", '
                                f'"{(home / ".codex" / "sessions").as_posix()}"]']
    (root / "trefoil.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    runner = Cli(root)
    runner.clock = clock
    runner.files = files
    runner.archive = archive
    return runner


def set_mode(cli, mode):
    path = cli.root / "trefoil.toml"
    path.write_text(path.read_text(encoding="utf-8").replace("[sessions]\n", f'[sessions]\nmode = "{mode}"\n'),
                    encoding="utf-8")


def test_cli_plan_compact_if_due_list(cli):
    code, out, err = cli("sessions", "plan")
    assert code == EXIT_OK and "to copy 2" in out and "Nothing was changed" in out
    assert not cli.archive.exists()
    code, out, err = cli("sessions", "compact", "--if-due")
    assert code == EXIT_OK, err
    assert "copied 4 session file(s)" in out and "originals untouched" in out
    code, out, _ = cli("sessions", "compact", "--if-due")
    assert "Not due" in out
    code, out, _ = cli("sessions", "list")
    assert code == EXIT_OK and "original in place" in out and "4 file(s)" in out


def test_cli_move_and_restore(cli):
    set_mode(cli, "move")
    code, out, err = cli("sessions", "compact")
    assert code == EXIT_OK, err
    assert "removed 3 original(s)" in out
    assert not cli.files["alpha"].exists() and cli.files["conv"].exists()
    code, out, _ = cli("sessions", "list", "--moved")
    assert out.count("original removed") == 3
    code, _, err = cli("sessions", "restore")
    assert code == EXIT_USAGE and "--all" in err
    code, out, err = cli("sessions", "restore", "--all")
    assert code == EXIT_OK and out.count("restored ") == 3
    assert cli.files["alpha"].exists()


def test_cli_bad_settings_are_named(cli):
    set_mode(cli, "shred")
    code, _, err = cli("sessions", "plan")
    assert code == EXIT_USAGE and "mode must be one of" in err


@pytest.mark.parametrize("system, words", [
    ("linux", "30 4 * * *"),
    ("systemd", "OnCalendar=*-*-* 04:30:00"),
    ("mac", "<key>Hour</key><integer>4</integer>"),
    ("windows", "schtasks /Create /SC DAILY /ST 04:30"),
])
def test_cli_schedule_prints_and_installs_nothing(cli, system, words):
    code, out, _ = cli("sessions", "schedule", "--for", system)
    assert code == EXIT_OK and words in out and "sessions compact --if-due" in out
    assert not cli.archive.exists()


def test_cli_mining_reads_the_archive_when_sessions_is_set(cli):
    set_mode(cli, "move")
    cli("sessions", "compact")
    code, out, err = cli("crystallize", "mine", "--json")
    assert code == EXIT_OK, err
    import json

    every, _ = read_sessions([FIXTURES])
    assert json.loads(out)["sessions"] == len(every)  # three of them only from the archive: the originals are gone


def test_exit_code_problems_when_something_was_skipped(cli, monkeypatch):
    monkeypatch.setattr(sessions, "_hash_packed", lambda path: "")
    code, _, err = cli("sessions", "compact")
    assert code == EXIT_PROBLEMS and "did not read back" in err
