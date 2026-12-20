"""The shared MCP server, driven in-process through the SDK's own client."""

import json
from pathlib import Path

import anyio
import pytest
from mcp.client.client import Client

from trefoil.crystallizer.mining import mine
from trefoil.crystallizer.registry import Registry
from trefoil.crystallizer.transcripts import Action, Session, read_sessions
from trefoil.mcp_server import CALL_TOOL, FIND_TOOL, build_server

FIXTURES = Path(__file__).parent / "fixtures" / "transcripts"
READ = "git_status_log_uv_run_pytest"
WRITE = "git_fetch_checkout_pull"


class Scripted:
    def __init__(self):
        self.ran = []

    def run(self, argv):
        self.ran.append(list(argv))
        return (1, "fatal: fixture failure") if "missing-branch" in argv else (0, f"ran {' '.join(argv)}")


@pytest.fixture
def registry(config, clock):
    registry = Registry(config.db_path, config.state_dir / "tools", clock=clock)
    registry.record(mine(read_sessions([FIXTURES])[0]))
    registry.approve(READ)
    return registry


def talk(server, conversation):
    async def main():
        async with Client(server) as client:
            return await conversation(client)

    return anyio.run(main)


def text(result):
    return "\n".join(block.text for block in result.content)


def test_only_enabled_tools_are_listed_with_schema_and_read_only_hint(registry):
    server = build_server(registry, Scripted())
    tools = talk(server, lambda client: client.list_tools()).tools
    assert [tool.name for tool in tools] == [READ]
    assert tools[0].description.startswith("[git] Runs in order: git status, git log, uv run pytest")
    assert tools[0].annotations.read_only_hint is False
    registry.approve(WRITE)
    tools = {tool.name: tool for tool in talk(server, lambda client: client.list_tools()).tools}
    assert set(tools) == {READ, WRITE}
    assert tools[WRITE].annotations.read_only_hint is False
    assert tools[WRITE].input_schema["required"] == ["checkout_arg"]


def test_calling_a_tool_runs_its_steps_and_counts_the_use(registry):
    executor = Scripted()
    result = talk(build_server(registry, executor), lambda client: client.call_tool(READ, {}))
    assert result.is_error is False
    assert executor.ran == [["git", "status", "--short"], ["git", "log", "--oneline", "-5"], ["uv", "run", "pytest", "-q"]]
    assert "$ git status --short" in text(result) and "[exit 0]" in text(result)
    assert registry.get(READ).uses == 1


def test_a_tool_that_is_not_enabled_cannot_be_called(registry):
    executor = Scripted()
    server = build_server(registry, executor)
    result = talk(server, lambda client: client.call_tool(WRITE, {"checkout_arg": "main"}))
    assert result.is_error is True and f"{WRITE} is not enabled" in text(result)
    registry.disable(READ)
    assert talk(server, lambda client: client.call_tool(READ, {})).is_error is True
    assert talk(server, lambda client: client.call_tool("nope", {})).is_error is True
    assert executor.ran == []


def test_invalid_arguments_are_refused_before_anything_runs(registry):
    registry.approve(WRITE)
    executor = Scripted()
    result = talk(build_server(registry, executor), lambda client: client.call_tool(WRITE, {"checkout_arg": "--force"}))
    assert result.is_error is True and "may not start with '-'" in text(result)
    assert executor.ran == [] and registry.get(WRITE).uses == 0


def test_a_failing_step_is_reported_as_an_error_result(registry):
    registry.approve(WRITE)
    executor = Scripted()
    result = talk(build_server(registry, executor), lambda client: client.call_tool(WRITE, {"checkout_arg": "missing-branch"}))
    assert result.is_error is True
    assert "fatal: fixture failure" in text(result) and "1 later step(s) were not run" in text(result)
    assert [argv[1] for argv in executor.ran] == ["fetch", "checkout"]


def test_rarely_used_tools_are_loaded_on_demand_through_the_meta_tools(registry):
    registry.approve(WRITE)
    registry.record_use(WRITE)  # the write tool is now the most used one
    executor = Scripted()
    server = build_server(registry, executor, max_tools=1)

    async def conversation(client):
        listed = [tool.name for tool in (await client.list_tools()).tools]
        found = json.loads(text(await client.call_tool(FIND_TOOL, {"query": "pytest"})))
        called = await client.call_tool(CALL_TOOL, {"name": READ, "arguments": {}})
        return listed, found, called

    listed, found, called = talk(server, conversation)
    assert listed == [WRITE, FIND_TOOL, CALL_TOOL]
    assert [tool["name"] for tool in found["tools"]] == [READ]
    assert found["tools"][0]["read_only"] is False and found["tools"][0]["input_schema"]["properties"] == {}
    assert called.is_error is False and len(executor.ran) == 3
    assert registry.get(READ).uses == 1


def test_meta_tools_are_not_listed_when_every_tool_fits(registry):
    names = [tool.name for tool in talk(build_server(registry, Scripted(), max_tools=8), lambda client: client.list_tools()).tools]
    assert FIND_TOOL not in names and CALL_TOOL not in names


def test_a_server_can_be_limited_to_one_domain(registry):
    other = [
        Session("claude", name, "fixture-model", (Action("ls src", True, ""), Action("cat README.md", True, "")), name)
        for name in ("one", "two", "three")
    ]
    registry.record(mine(other))
    everything = talk(build_server(registry, Scripted()), lambda client: client.list_tools()).tools
    only_ls = talk(build_server(registry, Scripted(), domain="ls"), lambda client: client.list_tools()).tools
    assert sorted(tool.name for tool in everything) == [READ, "ls_cat"]
    assert [tool.name for tool in only_ls] == ["ls_cat"]
    result = talk(build_server(registry, Scripted(), domain="ls"), lambda client: client.call_tool(READ, {}))
    assert result.is_error is True
