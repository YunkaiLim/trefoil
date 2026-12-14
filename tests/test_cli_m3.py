"""The crystallize, tools and mcp commands, called in-process on the synthetic fixtures."""

import json
import sys
from pathlib import Path

import anyio
import pytest

from trefoil.cli import EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE, Services, main
from trefoil.hardware import FakeBackend
from trefoil.hardware.fake import IDLE

from conftest import Capture, ManualClock

FIXTURES = Path(__file__).parent / "fixtures" / "transcripts"
READ = "git_status_log_uv_run_pytest"
WRITE = "git_fetch_checkout_pull"


class Cli:
    def __init__(self, root):
        self.root = root
        self.clock = ManualClock()
        self.questions = []
        self.answer = False

    def _confirm(self, question):
        self.questions.append(question)
        return self.answer

    def __call__(self, *argv):
        capture = Capture()
        services = Services(
            backend=lambda config: FakeBackend(IDLE),
            adapters=lambda config: {},
            clock=self.clock,
            out=capture.out,
            err=capture.err,
            confirm=self._confirm,
        )
        code = main(["--project", str(self.root), *argv], services)
        return code, capture.out.getvalue(), capture.err.getvalue()


@pytest.fixture
def cli(root):
    return Cli(root)


@pytest.fixture
def mined(cli):
    assert cli("crystallize", "mine", str(FIXTURES))[0] == EXIT_OK
    assert cli("tools", "approve", READ, "--yes")[0] == EXIT_OK
    return cli


def test_mine_reports_sessions_redactions_and_proposals(cli):
    code, out, err = cli("crystallize", "mine", str(FIXTURES))
    assert (code, err) == (EXIT_OK, "")
    assert "Read 5 session(s) with shell commands from 5 file(s) (3 claude, 2 codex)." in out
    assert "Redacted 3 secret-like value(s) before analysis." in out
    assert f"new    {READ}  [write, proposed]  seen 5x in 5 sessions (claude, codex)  replay passed" in out
    assert f"new    {WRITE}  [write, proposed]  seen 4x in 4 sessions (claude, codex)  replay passed" in out
    assert "2 tool(s) wait for your approval." in out


def test_mine_json_and_second_run_marks_tools_as_known(mined):
    code, out, _ = mined("crystallize", "mine", str(FIXTURES), "--json")
    report = json.loads(out)
    assert code == EXIT_OK
    assert (report["files"], report["sessions"], report["redactions"]) == (5, 5, 3)
    assert [(tool["name"], tool["new"], tool["replay_passed"]) for tool in report["tools"]] == [(READ, False, True), (WRITE, False, True)]


def test_mine_reads_the_configured_transcript_folders_when_no_path_is_given(cli, root):
    (root / "trefoil.toml").write_text(f"[crystallizer]\ntranscripts = [{json.dumps(str(FIXTURES / 'claude'))}]\nmin_occurrences = 2\n", encoding="utf-8")
    code, out, _ = cli("crystallize", "mine")
    assert code == EXIT_OK
    assert "Read 3 session(s) with shell commands from 3 file(s) (3 claude)." in out
    assert READ in out


def test_mine_with_a_missing_path_or_nothing_to_propose(cli, root):
    code, _, err = cli("crystallize", "mine", str(root / "nowhere"))
    assert code == EXIT_USAGE and "no such transcript file or folder" in err
    (root / "empty").mkdir()
    code, out, _ = cli("crystallize", "mine", str(root / "empty"))
    assert code == EXIT_OK and "No sequence repeats often enough to propose a tool." in out


def test_bad_crystallizer_settings_are_a_usage_error(cli, root):
    (root / "trefoil.toml").write_text("[crystallizer]\nmin_steps = 1\n", encoding="utf-8")
    code, _, err = cli("crystallize", "mine", str(FIXTURES))
    assert code == EXIT_USAGE and "min_steps must be at least 2" in err


def test_tools_list_groups_by_domain_and_show_prints_steps_and_reasons(mined):
    code, out, _ = mined("tools", "list")
    assert code == EXIT_OK
    assert out.splitlines()[0] == "git:"
    assert f"  {WRITE}  [write, proposed]  used 0x  3 steps" in out
    code, out, _ = mined("tools", "show", WRITE)
    assert code == EXIT_OK
    assert "  2. git checkout <checkout_arg>" in out
    assert "Inputs: checkout_arg" in out
    assert "step 3: `git pull` is not a known read-only git command" in out
    assert "replay passed on 3 recorded run(s)" in out
    code, _, err = mined("tools", "show", "nope")
    assert code == EXIT_USAGE and "no tool named 'nope'" in err


def test_approve_shows_the_steps_and_asks_before_enabling_a_write_tool(mined):
    code, out, _ = mined("tools", "approve", WRITE)
    assert code == EXIT_OK
    assert "  3. git pull origin <checkout_arg>" in out and "Nothing was changed." in out
    assert mined.questions == [f"Enable {WRITE}? Any agent using the Trefoil MCP server will be able to run these steps."]
    assert f"{WRITE}  [write, proposed]" in mined("tools", "list")[1]
    mined.answer = True
    code, out, _ = mined("tools", "approve", WRITE)
    assert code == EXIT_OK and f"{WRITE} is enabled." in out
    assert f"{WRITE}  [write, enabled]" in mined("tools", "list")[1]


def test_approve_with_yes_does_not_ask_and_disable_retire_change_state(mined):
    assert mined("tools", "approve", WRITE, "--yes")[0] == EXIT_OK
    assert mined.questions == []
    assert f"{WRITE} is disabled." in mined("tools", "disable", WRITE)[1]
    assert f"{WRITE} is retired." in mined("tools", "retire", WRITE)[1]
    assert WRITE not in mined("tools", "list")[1]
    listed = json.loads(mined("tools", "list", "--all", "--json")[1])
    assert {tool["name"]: tool["state"] for tool in listed} == {READ: "enabled", WRITE: "retired"}
    code, _, err = mined("tools", "approve", WRITE, "--yes")
    assert code == EXIT_USAGE and "retired" in err


def test_replay_command_passes_for_the_fixture_tools(mined):
    code, out, _ = mined("crystallize", "replay")
    assert code == EXIT_OK
    assert f"PASS  {WRITE}  (3 recorded run(s))" in out and "2 passed, 0 failed" in out
    code, out, _ = mined("crystallize", "replay", READ)
    assert code == EXIT_OK and "1 passed, 0 failed" in out


def test_savings_report_per_tool_and_total(mined):
    code, out, _ = mined("crystallize", "savings")
    assert code == EXIT_OK
    assert out.splitlines()[0].split() == ["tool", "before", "after", "saved/use", "uses", "saved", "seen", "would", "have", "saved"]
    assert "Total saved by actual use: ~0 tokens." in out
    assert "Method: estimate: 4 characters per token" in out
    report = json.loads(mined("crystallize", "savings", "--json")[1])
    assert report["total_would_have_saved"] == sum(row["would_have_saved"] for row in report["tools"]) > 0


def test_review_flags_unused_tools_and_changes_nothing(mined):
    code, out, _ = mined("tools", "review")
    assert code == EXIT_OK and "Nothing to review" in out
    mined.clock.advance(days=40)
    code, out, _ = mined("tools", "review")
    assert code == EXIT_PROBLEMS
    assert f"{READ}: unused: never used in the 40 days since it was added" in out
    assert f"{READ}  [write, enabled]" in mined("tools", "list")[1]


def test_empty_registry_messages(cli):
    assert "No tools yet." in cli("tools", "list")[1]
    assert "No tools yet." in cli("crystallize", "savings")[1]
    assert "No tools to replay." in cli("crystallize", "replay")[1]


def test_mcp_config_prints_a_server_entry_for_this_project(cli, root):
    code, out, _ = cli("mcp", "config")
    entry = json.loads(out)["mcpServers"]["trefoil"]
    assert code == EXIT_OK
    assert entry == {"command": "trefoil", "args": ["--project", str(root), "mcp", "serve"]}


def test_the_stdio_server_answers_a_real_client_over_pipes(mined, root):
    """End to end: `trefoil mcp serve` as a child process, spoken to with the SDK's stdio client."""
    from mcp.client.stdio import StdioServerParameters, stdio_client
    from mcp.client.session import ClientSession

    params = StdioServerParameters(command=sys.executable, args=["-m", "trefoil.cli", "--project", str(root), "mcp", "serve"])

    async def main():
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                return [tool.name for tool in (await session.list_tools()).tools]

    assert anyio.run(main) == [READ]


def test_mcp_config_falls_back_to_uv(cli, root, monkeypatch):
    from pathlib import Path
    monkeypatch.setattr("trefoil.cli_tools.shutil.which", lambda name: None)
    entry = json.loads(cli("mcp", "config")[1])["mcpServers"]["trefoil"]
    assert entry == {"command": "uv", "args": ["run", "--directory", str(Path(__file__).resolve().parents[1]),
                                               "trefoil", "--project", str(root), "mcp", "serve"]}
