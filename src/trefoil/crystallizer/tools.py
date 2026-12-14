"""Running a crystallized tool, for real or against a recording.

A tool is a list of argv templates. Steps run in order without a shell and stop
at the first failure. The same code path serves the MCP server (real processes)
and the replay test (answers come from the recording, nothing is executed).
"""

from __future__ import annotations

import os
import tempfile
import time
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

OUTPUT_LIMIT = 20000
VALUE_LIMIT = 4000
_CMD_METACHARACTERS = set('&|<>^%"\r\n')


class ToolInputError(ValueError):
    """The arguments do not fit the tool's input schema."""


@dataclass(frozen=True)
class StepRun:
    argv: tuple[str, ...]
    exit_code: int
    output: str


@dataclass(frozen=True)
class ToolRun:
    steps: tuple[StepRun, ...]
    planned: int

    @property
    def ok(self) -> bool:
        return len(self.steps) == self.planned and all(step.exit_code == 0 for step in self.steps)

    def text(self) -> str:
        parts = []
        for step in self.steps:
            parts.append(f"$ {subprocess.list2cmdline(step.argv)}\n{step.output.rstrip()}\n[exit {step.exit_code}]")
        if len(self.steps) < self.planned:
            parts.append(f"Stopped: {self.planned - len(self.steps)} later step(s) were not run.")
        return "\n\n".join(parts)


class Executor(Protocol):
    def run(self, argv: Sequence[str]) -> tuple[int, str]: ...


def validate_inputs(definition: Mapping[str, Any], arguments: Mapping[str, Any] | None) -> dict[str, str]:
    """Check arguments against the tool's schema. The SDK's low-level server does not do this for us."""
    arguments = dict(arguments or {})
    properties = definition["input_schema"].get("properties", {})
    problems = [f"unknown input '{name}'" for name in arguments if name not in properties]
    problems += [f"missing input '{name}'" for name in definition["input_schema"].get("required", []) if name not in arguments]
    bare = {
        token["param"]
        for step in definition["steps"]
        for token in step["argv"]
        if isinstance(token, dict) and not token.get("prefix")
    }
    for name, value in arguments.items():
        if name not in properties:
            continue
        if not isinstance(value, str):
            problems.append(f"input '{name}' must be a string")
        elif not value or len(value) > VALUE_LIMIT or "\x00" in value or "\n" in value or "\r" in value:
            problems.append(f"input '{name}' must be one non-empty line of at most {VALUE_LIMIT} characters")
        elif name in bare and value.startswith("-"):
            problems.append(f"input '{name}' may not start with '-': it would be read as an option")
    if problems:
        raise ToolInputError("; ".join(problems))
    return arguments


def render(definition: Mapping[str, Any], inputs: Mapping[str, str]) -> list[list[str]]:
    """The exact argv of every step for these inputs."""
    return [
        [token if isinstance(token, str) else token.get("prefix", "") + inputs[token["param"]] for token in step["argv"]]
        for step in definition["steps"]
    ]


def run_tool(definition: Mapping[str, Any], arguments: Mapping[str, Any] | None, executor: Executor) -> ToolRun:
    commands = render(definition, validate_inputs(definition, arguments))
    done: list[StepRun] = []
    for step, argv in zip(definition["steps"], commands, strict=True):
        # Split only at structural delimiters from the template. A tool input
        # containing a pipe is always passed as data.
        boundaries = [i for i, token in enumerate(step["argv"]) if token == "|"]
        if boundaries and isinstance(executor, SubprocessExecutor):
            stages = [argv[start + 1:end] for start, end in zip([-1, *boundaries], [*boundaries, len(argv)], strict=True)]
            exit_code, output = executor.pipeline(stages)
        else:
            exit_code, output = executor.run(argv)
        done.append(StepRun(tuple(argv), exit_code, output))
        if exit_code != 0:
            break
    return ToolRun(tuple(done), planned=len(commands))


class SubprocessExecutor:
    """Runs steps as child processes of Trefoil, in the project root, without a shell."""

    def __init__(self, cwd: Path, timeout: float = 300.0) -> None:
        self.cwd = Path(cwd)
        self.timeout = timeout

    def pipeline(self, stages: Sequence[Sequence[str]]) -> tuple[int, str]:
        from trefoil.procs import terminate_own_child
        children = []
        deadline = time.monotonic() + self.timeout
        with tempfile.TemporaryFile() as output:
            try:
                for i, argv in enumerate(stages):
                    program = shutil.which(argv[0])
                    if not program:
                        return 127, f"{argv[0]}: not found on PATH"
                    if os.name == "nt" and program.lower().endswith((".cmd", ".bat")):
                        return 126, "batch stages are not supported in pipelines"
                    child = subprocess.Popen(
                        [program, *argv[1:]], cwd=self.cwd,
                        stdin=children[-1].stdout if children else subprocess.DEVNULL,
                        stdout=output if i == len(stages) - 1 else subprocess.PIPE,
                        stderr=output,
                    )
                    if children:
                        children[-1].stdout.close()
                    children.append(child)
                for child in reversed(children):
                    child.wait(timeout=max(0, deadline - time.monotonic()))
                output.seek(0)
                return children[-1].returncode, output.read(OUTPUT_LIMIT).decode("utf-8", "replace")
            except subprocess.TimeoutExpired:
                return 124, "pipeline timed out"
            except OSError as exc:
                return 126, str(exc)
            finally:
                for child in reversed(children):
                    if child.stdout:
                        child.stdout.close()
                    if child.poll() is None:
                        terminate_own_child(child)
                        child.wait()

    def run(self, argv: Sequence[str]) -> tuple[int, str]:
        program = shutil.which(argv[0])
        if program is None:
            return 127, f"{argv[0]}: not found on PATH"
        if os.name == "nt" and program.lower().endswith((".bat", ".cmd")) and any(_CMD_METACHARACTERS & set(arg) for arg in argv[1:]):
            return 126, f"{argv[0]} is a batch file; refusing arguments that cmd.exe would interpret"
        try:
            finished = subprocess.run(  # noqa: S603 - argv list, never a shell
                [program, *argv[1:]],
                cwd=self.cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=self.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return 124, f"timed out after {self.timeout:g} s"
        except OSError as exc:
            return 126, f"could not start: {exc.strerror or exc}"
        output = finished.stdout.decode("utf-8", errors="replace")
        if len(output) > OUTPUT_LIMIT:
            output = output[:OUTPUT_LIMIT] + "\n[output cut]"
        return finished.returncode, output


# -- replay -----------------------------------------------------------------------------------


class RecordingExecutor:
    """Answers each step from a recorded run and notes any command that differs from it."""

    def __init__(self, recorded: Sequence[Mapping[str, Any]]) -> None:
        self._recorded = list(recorded)
        self._next = 0
        self.problems: list[str] = []

    def run(self, argv: Sequence[str]) -> tuple[int, str]:
        if self._next >= len(self._recorded):
            self.problems.append(f"ran an extra command: {list(argv)}")
            return 1, ""
        expected = self._recorded[self._next]
        self._next += 1
        if list(argv) != list(expected["argv"]):
            self.problems.append(f"step {self._next}: ran {list(argv)}, the recording has {list(expected['argv'])}")
            return 1, ""
        return int(expected.get("exit_code", 0)), str(expected.get("output", ""))

    @property
    def remaining(self) -> int:
        return len(self._recorded) - self._next


@dataclass
class ReplayResult:
    name: str
    cases: int = 0
    problems: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.cases > 0 and not self.problems


def replay(definition: Mapping[str, Any]) -> ReplayResult:
    """Run the tool against every recorded case: same inputs must give the same commands and results."""
    result = ReplayResult(str(definition.get("name", "")))
    for number, case in enumerate(definition.get("replay", []), start=1):
        result.cases += 1
        executor = RecordingExecutor(case["steps"])
        try:
            run = run_tool(definition, case["inputs"], executor)
        except ToolInputError as exc:
            result.problems.append(f"case {number}: recorded inputs are not accepted: {exc}")
            continue
        result.problems += [f"case {number}: {problem}" for problem in executor.problems]
        if executor.remaining and not executor.problems:
            result.problems.append(f"case {number}: {executor.remaining} recorded step(s) were never run")
        recorded = [(int(step.get("exit_code", 0)), str(step.get("output", ""))) for step in case["steps"]]
        if not executor.problems and [(step.exit_code, step.output) for step in run.steps] != recorded[: len(run.steps)]:
            result.problems.append(f"case {number}: results differ from the recording")
    if not result.cases:
        result.problems.append("no recorded runs to replay")
    return result
