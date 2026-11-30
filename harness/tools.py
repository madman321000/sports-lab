"""Tool interface, registry, and the built-in workspace tools.

The loop runs every model tool call through `ToolRegistry.call`, which validates the
arguments and turns every failure into an error `ToolResult` the model can read. The
built-in tools act on one workspace directory, and ask a policy before every action.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Callable, Protocol

# Argument types a tool may declare. bool is checked before int, so True is not an int.
PARAM_TYPES: dict[type, str] = {str: "str", int: "int", float: "float", bool: "bool",
                                list: "list", dict: "dict"}
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")

# Environment variables passed to run_command. Everything else (tokens, keys) is dropped.
COMMAND_ENV_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR")
DEFAULT_COMMAND_TIMEOUT_S = 60.0
DEFAULT_MAX_OUTPUT_CHARS = 20_000


@dataclass(frozen=True)
class ToolResult:
    ok: bool
    output: str
    error: str | None = None


@dataclass(frozen=True)
class Tool:
    """A named action the model may call. `handler(**arguments)` returns str or ToolResult."""

    name: str
    description: str
    params: dict[str, type]
    handler: Callable[..., Any]

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _NAME_RE.match(self.name):
            raise ValueError(f"tool name must match {_NAME_RE.pattern}: {self.name!r}")
        for pname, ptype in self.params.items():
            if not isinstance(pname, str) or not _NAME_RE.match(pname):
                raise ValueError(f"{self.name}: bad parameter name {pname!r}")
            if ptype not in PARAM_TYPES:
                raise ValueError(f"{self.name}.{pname}: unsupported type {ptype!r}")
        if not callable(self.handler):
            raise TypeError(f"{self.name}: handler must be callable")

    def spec(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description,
                "params": {p: PARAM_TYPES[t] for p, t in self.params.items()}}


def _type_ok(value: Any, expected: type) -> bool:
    if expected is bool:
        return isinstance(value, bool)
    if expected is int:
        return isinstance(value, int) and not isinstance(value, bool)
    if expected is float:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, expected)


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"tool already registered: {tool.name}")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool:
        """Return the tool, or raise KeyError."""
        return self._tools[name]

    def specs(self) -> list[dict[str, Any]]:
        return [self._tools[n].spec() for n in sorted(self._tools)]

    def call(self, name: str, arguments: Any) -> ToolResult:
        """Run a tool. Never raises: every failure comes back as an error result."""
        tool = self._tools.get(name)
        if tool is None:
            return _error(f"unknown tool: {name!r}")
        if not isinstance(arguments, dict):
            return _error(f"{name}: arguments must be an object")
        missing = sorted(set(tool.params) - set(arguments))
        if missing:
            return _error(f"{name}: missing arguments: {missing}")
        extra = sorted(str(k) for k in set(arguments) - set(tool.params))
        if extra:
            return _error(f"{name}: unexpected arguments: {extra}")
        for pname, ptype in tool.params.items():
            if not _type_ok(arguments[pname], ptype):
                return _error(f"{name}: argument {pname!r} must be {PARAM_TYPES[ptype]}")
        try:
            out = tool.handler(**arguments)
        except Exception as exc:  # the model sees the failure; the loop keeps going
            return _error(f"{name}: {type(exc).__name__}: {exc}")
        if isinstance(out, ToolResult):
            return out
        if isinstance(out, str):
            return ToolResult(ok=True, output=out)
        return _error(f"{name}: handler returned {type(out).__name__}, not str")


def _error(message: str) -> ToolResult:
    return ToolResult(ok=False, output="", error=message)


# --- built-in tools -----------------------------------------------------------------


class PolicyDecision(Protocol):
    allowed: bool
    reason: str


class PolicyLike(Protocol):
    """What the built-ins need from a policy (harness/policy.py provides one)."""

    def check_read(self, path: str) -> PolicyDecision: ...
    def check_write(self, path: str) -> PolicyDecision: ...
    def check_command(self, argv: list[str]) -> PolicyDecision: ...


def _cap(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[truncated {len(text) - limit} chars]"


def _read_capped(stream: BinaryIO, limit: int) -> str:
    """Read at most about `limit` chars from the start of a binary stream."""
    stream.seek(0)
    data = stream.read(limit * 4 + 1)  # a UTF-8 char is at most 4 bytes
    total = stream.seek(0, os.SEEK_END)
    text = data.decode("utf-8", errors="replace")
    if len(text) > limit or total > len(data):
        return text[:limit] + "\n[truncated]"
    return text


def _denied(decision: PolicyDecision) -> ToolResult | None:
    if decision.allowed:
        return None
    return _error(f"denied by policy: {decision.reason}")


@dataclass(frozen=True)
class CommandOutcome:
    returncode: int | None  # None when the command timed out and was killed
    stdout: str
    stderr: str


def run_argv(argv: list[str], cwd: Path, *, timeout_s: float,
             max_output_chars: int, stdin_data: bytes | None = None) -> CommandOutcome:
    """Run an argv list (no shell) in `cwd` with a minimal environment and a timeout.

    Used by `run_command` and by the eval graders, so both run commands the same way.
    Output goes to temporary files, not pipes, so a descendant that escapes the kill
    cannot hold the call open. A new session lets a timeout kill the whole process
    group. Each stream is capped at half of `max_output_chars`. Standard input is
    empty, or `stdin_data` when given.
    """
    env = {k: os.environ[k] for k in COMMAND_ENV_KEYS if k in os.environ}
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err, \
            tempfile.TemporaryFile() as inp:
        inp.write(stdin_data or b"")
        inp.seek(0)
        proc = subprocess.Popen(list(argv), cwd=cwd, env=env, shell=False,
                                stdin=inp, stdout=out, stderr=err,
                                start_new_session=True)
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            return CommandOutcome(None, "", "")
        half = max(1, max_output_chars // 2)
        return CommandOutcome(proc.returncode, _read_capped(out, half),
                              _read_capped(err, half))


def builtin_tools(workspace: str | Path, policy: PolicyLike, *,
                  command_timeout_s: float = DEFAULT_COMMAND_TIMEOUT_S,
                  max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS) -> list[Tool]:
    """read_file, list_dir, write_file, run_command, all confined to `workspace`.

    Each tool refuses paths that resolve outside the workspace (absolute paths, `..`,
    symlinks) on its own, then asks the policy, then acts.

    Known limits: the path check happens before the read or write, so a process
    changing symlinks in between could race it; and a command's descendant that leaves
    its process group (for example with setsid) is not killed at the timeout, though
    it cannot keep the call from returning. Command output is spooled to temporary
    files without a size limit, so disk use is bounded only by the timeout (and, for
    such a descendant, by its lifetime); budgets and the command policy limit this.
    """
    root = Path(workspace).resolve(strict=True)

    def inside(path: str) -> Path | None:
        if Path(path).is_absolute():
            return None
        resolved = (root / path).resolve()
        if resolved != root and root not in resolved.parents:
            return None
        return resolved

    def outside(path: str) -> ToolResult:
        return _error(f"path is outside the workspace: {path!r}")

    def read_file(path: str) -> ToolResult | str:
        target = inside(path)
        if target is None:
            return outside(path)
        if (denied := _denied(policy.check_read(path))) is not None:
            return denied
        if not target.is_file():  # a FIFO or device could block or never end
            return _error(f"read_file: not a regular file: {path!r}")
        with target.open("rb") as fh:
            return _read_capped(fh, max_output_chars)

    def list_dir(path: str) -> ToolResult | str:
        target = inside(path)
        if target is None:
            return outside(path)
        if (denied := _denied(policy.check_read(path))) is not None:
            return denied
        names = sorted(p.name + ("/" if p.is_dir() else "") for p in target.iterdir())
        return _cap("\n".join(names), max_output_chars)

    def write_file(path: str, content: str) -> ToolResult | str:
        target = inside(path)
        if target is None:
            return outside(path)
        if (denied := _denied(policy.check_write(path))) is not None:
            return denied
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"wrote {len(content)} chars to {path}"

    def run_command(argv: list) -> ToolResult | str:
        if not argv or not all(isinstance(a, str) and a for a in argv):
            return _error("run_command: argv must be a non-empty list of non-empty strings")
        if (denied := _denied(policy.check_command(list(argv)))) is not None:
            return denied
        outcome = run_argv(list(argv), root, timeout_s=command_timeout_s,
                           max_output_chars=max_output_chars)
        if outcome.returncode is None:
            return _error(f"run_command: timed out after {command_timeout_s:g}s")
        return (f"exit code {outcome.returncode}\n"
                f"--- stdout ---\n{outcome.stdout}\n--- stderr ---\n{outcome.stderr}")

    return [
        Tool("read_file", "Read a UTF-8 text file in the workspace.", {"path": str}, read_file),
        Tool("list_dir", "List a workspace directory; directories end with '/'.",
             {"path": str}, list_dir),
        Tool("write_file", "Write a UTF-8 text file in the workspace, creating parents.",
             {"path": str, "content": str}, write_file),
        Tool("run_command", "Run a command (argv list, no shell) in the workspace root.",
             {"argv": list}, run_command),
    ]
