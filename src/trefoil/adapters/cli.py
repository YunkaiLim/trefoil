"""Adapters that shell out to the vendors' official CLIs. Nothing else is ever contacted.

The prompt always travels on stdin: no command-line length limit, and no quoting
of long text through Windows ``.cmd`` shims.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Sequence

from trefoil.adapters.base import RunRequest, RunResult, SpawnCallback
from trefoil.gitutil import git
from trefoil.procs import terminate_own_child

Which = Callable[[str], str | None]
_POLL_S = 0.2


def _feed(stdin, data: bytes) -> None:
    """Write the prompt and close stdin. A child that exits early is not an error here."""
    try:
        stdin.write(data)
    except (OSError, ValueError):
        pass
    finally:
        try:
            stdin.close()
        except (OSError, ValueError):
            pass


class CliAdapter:
    """Shared behavior. A vendor adapter only declares its command line."""

    name = "cli"
    default_command: tuple[str, ...] = ()

    def __init__(self, command: Sequence[str] = (), which: Which = shutil.which, *,
                 permission_mode: str = "", sandbox: str = "", extra_args: Sequence[str] = ()):
        self.permission_mode = permission_mode
        self.sandbox = sandbox
        self._args = tuple(extra_args)
        self._override = tuple(command)
        self._which = which

    # -- what subclasses declare -----------------------------------------

    def extra_args(self, request: RunRequest) -> list[str]:
        """Flags for model and turn limits, added to configured commands too."""
        return []

    def extract_final_text(self, stdout: str) -> str:
        return stdout.strip()

    # -- shared machinery ------------------------------------------------

    @property
    def command(self) -> tuple[str, ...]:
        return self._override or self.default_command

    def find(self) -> str | None:
        return self._which(self.command[0]) if self.command else None

    def build_argv(self, request: RunRequest) -> list[str]:
        return [*self.command, *self._args, *self.extra_args(request)]

    def usage_metadata(self, stdout: str, stderr: str) -> tuple[str, int | None]:
        return "", None

    def read_usage(self) -> float | None:
        return None

    def run(self, request: RunRequest, on_spawn: SpawnCallback | None = None) -> RunResult:
        argv = self.build_argv(request)
        executable = self.find()
        if executable is None:
            return RunResult(exit_code=None, error=f"{self.name} CLI not found on PATH (looked for {argv[0]!r})")
        argv[0] = executable
        request.job_dir.mkdir(parents=True, exist_ok=True)
        stdout_path = request.job_dir / "stdout.txt"
        stderr_path = request.job_dir / "stderr.txt"
        started = time.monotonic()
        timed_out = False
        cancelled = False
        with stdout_path.open("wb") as out, stderr_path.open("wb") as err:
            try:
                child = subprocess.Popen(
                    argv,
                    stdin=subprocess.PIPE,
                    stdout=out,
                    stderr=err,
                    cwd=request.cwd,
                    **_own_process_group(),
                )
            except OSError as exc:
                return RunResult(exit_code=None, error=f"could not start {argv[0]}: {exc}")
            if on_spawn is not None:
                on_spawn(child.pid)
            feeder = threading.Thread(target=_feed, args=(child.stdin, request.prompt.encode("utf-8")), daemon=True)
            feeder.start()
            deadline = None if request.timeout_s is None else started + request.timeout_s
            try:
                while True:
                    try:
                        child.wait(timeout=_POLL_S)
                        break
                    except subprocess.TimeoutExpired:
                        if request.cancel is not None and request.cancel.is_set():
                            cancelled = True
                        elif deadline is not None and time.monotonic() >= deadline:
                            timed_out = True
                        else:
                            continue
                        terminate_own_child(child)
                        child.wait()
                        break
            except BaseException:
                terminate_own_child(child)
                child.wait()
                raise
            finally:
                feeder.join(timeout=5.0)
        duration = time.monotonic() - started
        stdout = stdout_path.read_text(encoding="utf-8", errors="replace")
        stderr = stderr_path.read_text(encoding="utf-8", errors="replace")
        model, tokens = self.usage_metadata(stdout, stderr)
        error = ""
        if cancelled:
            error = "cancelled: the worker was asked to stop"
        elif timed_out:
            error = f"timed out after {request.timeout_s:.0f}s; Trefoil stopped the process it started"
        elif child.returncode != 0:
            tail = stderr.strip()[-500:]
            error = f"{self.name} CLI exited with code {child.returncode}" + (f": {tail}" if tail else "")
        return RunResult(
            exit_code=child.returncode, model=model or request.model, tokens_used=tokens,
            final_text=self.extract_final_text(stdout),
            duration_s=duration,
            timed_out=timed_out,
            cancelled=cancelled,
            error=error,
            diagnostics=stderr + "\n" + stdout if child.returncode else "",
        )


def _own_process_group() -> dict:
    """Give the child its own group so a Ctrl-C aimed at Trefoil is handled by Trefoil."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


class ClaudeAdapter(CliAdapter):
    """Claude Code in print mode: ``claude -p`` reads the prompt from stdin."""

    name = "claude"
    default_command = ("claude", "-p", "--output-format", "json")

    def extra_args(self, request: RunRequest) -> list[str]:
        args: list[str] = []
        if self.permission_mode:
            args += ["--permission-mode", self.permission_mode]
        if request.max_turns is not None:
            args += ["--max-turns", str(request.max_turns)]
        if request.model:
            args += ["--model", request.model]
        return args

    def extract_final_text(self, stdout: str) -> str:
        try:
            payload = json.loads(stdout)
        except ValueError:
            return stdout.strip()
        if isinstance(payload, dict) and isinstance(payload.get("result"), str):
            return payload["result"].strip()
        return stdout.strip()


class CodexAdapter(CliAdapter):
    """Codex CLI non-interactive mode: ``codex exec -`` reads the prompt from stdin."""

    name = "codex"
    default_command = ("codex", "exec")

    def build_argv(self, request: RunRequest) -> list[str]:
        argv = list(self.command)
        if argv[-1] == "-":
            argv.pop()
        return [*argv, *self._args, *self.extra_args(request), "-"]

    def extra_args(self, request: RunRequest) -> list[str]:
        args = ["--sandbox", self.sandbox or "workspace-write"]
        if request.canary or git(request.cwd, "rev-parse", "--is-inside-work-tree")[1].strip() != "true":
            if "--skip-git-repo-check" not in (*self.command, *self._args):
                args.append("--skip-git-repo-check")
        if request.model:
            args += ["--model", request.model]
        return args

    def usage_metadata(self, stdout: str, stderr: str) -> tuple[str, int | None]:
        # Prefer the CLI's diagnostic header and trailer to agent prose.
        text = re.sub(r"\x1b\[[0-9;]*m", "", stderr or stdout)
        header = re.search(r"(?im)^model:\s*(\S+)", text)
        counts = re.findall(r"(?im)^tokens used:?\s*([\d,]+)", text)
        model = header[1] if header else ""
        total = int(counts[-1].replace(",", "")) if counts and counts[-1].replace(",", "").isdigit() else None
        for line in stdout.splitlines():
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if isinstance(event.get("model"), str):
                model = event["model"]
            usage = event.get("usage")
            if isinstance(usage, dict):
                n = usage.get("total_tokens")
                if n is None and all(isinstance(usage.get(k), int) for k in ("input_tokens", "output_tokens")):
                    n = usage["input_tokens"] + usage["output_tokens"]
                if isinstance(n, int) and 0 <= n < 2**63:
                    total = n
        return model, total


class GeminiAdapter(CliAdapter):
    """Gemini CLI: with piped stdin and no terminal it runs once and exits."""

    name = "gemini"
    default_command = ("gemini",)

    def extra_args(self, request: RunRequest) -> list[str]:
        return ["--model", request.model] if request.model else []
