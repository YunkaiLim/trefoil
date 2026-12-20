"""Transcript readers, exercised only on the synthetic fixtures."""

from pathlib import Path

from trefoil.crystallizer.transcripts import find_transcripts, read_session, read_sessions

FIXTURES = Path(__file__).parent / "fixtures" / "transcripts"


def test_claude_code_log_becomes_a_session_of_shell_actions():
    session = read_session(FIXTURES / "claude" / "alpha.jsonl")
    assert (session.vendor, session.model, session.session_id) == ("claude", "fixture-claude-model-1", "fixture-claude-alpha")
    assert [action.command for action in session.actions[:3]] == ["git status --short", "git log --oneline -5", "uv run pytest -q"]
    assert session.actions[2].output == "12 passed in 0.31s\n"
    assert all(action.ok for action in session.actions)
    assert session.started is not None and session.started.tzinfo is not None


def test_codex_rollout_becomes_a_session_and_unwraps_the_shell_wrapper():
    session = read_session(FIXTURES / "codex" / "delta.jsonl")
    assert (session.vendor, session.model, session.session_id) == ("codex", "fixture-codex-model-1", "fixture-codex-delta")
    assert session.actions[3].command == "git fetch origin"
    assert session.actions[4].command == "git checkout release/1.2"
    assert session.actions[4].exit_code == 0 and session.actions[4].ok


def test_failed_commands_are_marked_not_ok():
    session = read_session(FIXTURES / "claude" / "bravo.jsonl")
    assert [action.ok for action in session.actions][-1] is False


def test_secrets_are_redacted_before_anything_is_parsed():
    session = read_session(FIXTURES / "claude" / "bravo.jsonl")
    everything = "\n".join(action.command + action.output for action in session.actions)
    for secret in ("fixture-token-not-real-0001", "correct-horse-fixture", "AKIAIOSFODNN7EXAMPLE"):
        assert secret not in everything
    assert session.redactions == 3
    assert "deploy-fixture --token [REDACTED:value] --env staging" in everything


def test_read_sessions_walks_folders_and_reports_what_it_skipped(tmp_path):
    (tmp_path / "notes.jsonl").write_text('{"hello": "world"}\n', encoding="utf-8")
    (tmp_path / "broken.jsonl").write_text("not json at all\n", encoding="utf-8")
    sessions, notes = read_sessions([FIXTURES, tmp_path])
    assert len(find_transcripts([FIXTURES])) == 5
    assert sorted((session.vendor, session.session_id) for session in sessions) == [
        ("claude", "fixture-claude-alpha"),
        ("claude", "fixture-claude-bravo"),
        ("claude", "fixture-claude-charlie"),
        ("codex", "fixture-codex-delta"),
        ("codex", "fixture-codex-echo"),
    ]
    assert len(notes) == 2 and all("not a Claude Code or Codex session log" in note for note in notes)


def test_a_call_without_a_recorded_result_is_not_an_action(tmp_path):
    source = (FIXTURES / "claude" / "charlie.jsonl").read_text(encoding="utf-8").splitlines()
    cut = tmp_path / "cut.jsonl"
    cut.write_text("\n".join(source[:-1]) + "\n", encoding="utf-8")  # drop the last tool_result
    assert len(read_session(cut).actions) == len(read_session(FIXTURES / "claude" / "charlie.jsonl").actions) - 1


def test_custom_exec_literals_never_execute_js_and_empty_sessions_give_notes(tmp_path):
    import json
    from trefoil.crystallizer.mining import mine
    for index in range(3):
        rows = []
        for i, command in enumerate(["git status", "git log"]):
            rows.extend([{"type": "custom_tool_call", "name": "exec", "call_id": str(i),
                          "input": 'text(await tools.exec_command({cmd:"' + command + '"}))'},
                         {"type": "custom_tool_call_output", "call_id": str(i), "output": "ok"}])
        (tmp_path / f"{index}.jsonl").write_text("\n".join(json.dumps(x) for x in rows))
    (tmp_path / "empty.jsonl").write_text('{"type":"session_meta"}')
    sessions, notes = read_sessions([tmp_path])
    assert len(sessions) == 3 and len(mine(sessions)) == 1
    assert len(notes) == 1 and "empty.jsonl" in notes[0] and "0 actions" in notes[0]
