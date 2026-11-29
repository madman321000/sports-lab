"""Command line for the harness: `python3 -m harness smoke` and `python3 -m harness run`.

`smoke` builds a toy project with one failing and one passing unittest in a temporary
directory, then runs a session with a deterministic smoke model: it calls
`run_command` on `python3 -m unittest -v`, then answers with a summary built from
that command's actual output. It prints the summary, the private directory, the trace,
and the ledger, and exits 0 only when the session finishes and the summary names the
failing test. Traces and the ledger go to `$SPORTS_LAB_PRIVATE_DIR`, or to a new
temporary directory (kept, so the trace can be read) when that is not set.

`run --task TEXT --fake-script FILE` runs one session with the scripted fake model in
a fresh worktree on branch `agent/<run-id>` (see workspace.py), with the system
prompt from that worktree's AGENTS.md and the private notes (see context.py). It
needs `$SPORTS_LAB_PRIVATE_DIR`. The policy reads anything, writes anything not
protected, and runs only `python3 -m unittest`, in DENY mode (see policy.py). The
worktree and branch are kept for review; when the system prompt cannot be built, the
worktree is removed and the empty branch is kept. It exits 0 when the session finishes with a
final answer, 1 when it stops on a budget limit or a model error, and 2 on a usage or
setup error, which is reported before any worktree is made when the cause is the
private directory or the script. An invalid private directory makes `smoke` exit 2
too. If the trace or ledger cannot be opened, `run` exits 2 and keeps the worktree and
branch. No holdout is configured yet; it is added to the policy when one exists (M1).

No real model client exists yet; both commands use test doubles and no network.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from harness.budget import Budget
from harness.context import build_system_prompt
from harness.ledger import Ledger
from harness.llm import FakeModel, Message, ModelResponse, ToolCall, Usage
from harness.loop import SessionResult, run_session
from harness.policy import ApprovalMode, Policy
from harness.tools import ToolRegistry, builtin_tools
from harness.trace import TraceWriter
from harness.workspace import (
    WorkspaceError,
    create_session_worktree,
    ensure_private_layout,
    new_run_id,
    remove_session_worktree,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PRIVATE_ENV = "SPORTS_LAB_PRIVATE_DIR"
UNITTEST_COMMAND = ("python3", "-m", "unittest")

SMOKE_FAILING_TEST = "test_addition_is_wrong"
SMOKE_TOY_TEST = f'''import unittest


class ToyTest(unittest.TestCase):
    def {SMOKE_FAILING_TEST}(self):
        self.assertEqual(1 + 1, 3)

    def test_addition_is_right(self):
        self.assertEqual(1 + 1, 2)
'''
SMOKE_TASK = "Run the toy project's tests and summarize the result."

_FAILED_TEST_RE = re.compile(r"^(?:FAIL|ERROR): (\S+)", re.MULTILINE)
_RESULT_RE = re.compile(r"^(OK\b.*|FAILED \(.*\))$", re.MULTILINE)


def summarize_unittest_output(output: str) -> str:
    """A one-line summary of `python3 -m unittest -v` output from run_command."""
    results = _RESULT_RE.findall(output)
    if not results:
        return "no unittest result found in the command output"
    result = results[-1]
    if result.startswith("OK"):
        return f"unittest passed: {result}"
    failed = list(dict.fromkeys(_FAILED_TEST_RE.findall(output)))
    return f"unittest failed: {', '.join(failed) or 'unknown tests'}; {result}"


class SmokeModel:
    """Deterministic model for `smoke`: run the tests, then summarize their output."""

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, messages: list[Message],
                 tool_specs: list[dict[str, Any]]) -> ModelResponse:
        self.calls += 1
        if self.calls == 1:
            call = ToolCall(id="smoke-1", name="run_command",
                            arguments={"argv": [*UNITTEST_COMMAND, "-v"]})
            return ModelResponse(text="Running the tests.", tool_calls=[call], usage=Usage())
        tool_output = next((m.content for m in reversed(messages) if m.role == "tool"), "")
        return ModelResponse(text=summarize_unittest_output(tool_output), tool_calls=[],
                             usage=Usage())


def _registry(workspace: Path, private: Path) -> ToolRegistry:
    policy = Policy(workspace, read_allow=["*"], write_allow=["*"],
                    command_allow=[UNITTEST_COMMAND], mode=ApprovalMode.DENY,
                    private_dir=private)
    registry = ToolRegistry()
    for tool in builtin_tools(workspace, policy):
        registry.register(tool)
    return registry


def _session(task: str, model: Any, workspace: Path, private: Path, budget: Budget,
             run_id: str, branch: str, system_prompt: str | None) -> tuple[SessionResult, Path]:
    trace_path = private / "traces" / f"{run_id}.jsonl"
    registry = _registry(workspace, private)
    with TraceWriter(trace_path) as trace, Ledger(private / "ledger.db") as ledger:
        result = run_session(task, model, registry, budget, trace, ledger, run_id,
                             branch=branch, system_prompt=system_prompt)
    return result, trace_path.resolve()


def cmd_smoke(args: argparse.Namespace) -> int:
    configured = os.environ.get(PRIVATE_ENV)
    try:
        if configured:
            private = ensure_private_layout(configured)
        else:
            private = ensure_private_layout(Path(tempfile.mkdtemp(prefix="sports-lab-smoke-")))
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    toy = Path(tempfile.mkdtemp(prefix="sports-lab-toy-")).resolve()
    try:
        (toy / "test_toy.py").write_text(SMOKE_TOY_TEST, encoding="utf-8")
        result, trace_path = _session(SMOKE_TASK, SmokeModel(), toy, private,
                                      Budget(max_steps=5, max_tokens=None, max_cost_usd=None,
                                             max_wall_s=120),
                                      new_run_id(), "smoke", None)
    finally:
        shutil.rmtree(toy, ignore_errors=True)
    print(f"summary: {result.final_text}")
    print(f"status: {result.status}")
    print(f"private dir: {private}")
    print(f"trace: {trace_path}")
    print(f"ledger: {private / 'ledger.db'}")
    ok = (result.status == "done" and SMOKE_FAILING_TEST in result.final_text
          and "FAILED" in result.final_text)
    if not ok:
        print("smoke: FAIL (the summary does not report the failing toy test)",
              file=sys.stderr)
    return 0 if ok else 1


def cmd_run(args: argparse.Namespace) -> int:
    configured = os.environ.get(PRIVATE_ENV)
    if not configured:
        print(f"error: {PRIVATE_ENV} must be set for run", file=sys.stderr)
        return 2
    try:
        model = FakeModel.from_json(args.fake_script)
    except (OSError, ValueError) as exc:
        print(f"error: cannot load the fake script: {exc}", file=sys.stderr)
        return 2
    try:
        budget = Budget(max_steps=args.max_steps, max_tokens=args.max_tokens,
                        max_cost_usd=args.max_cost_usd, max_wall_s=args.max_wall_s)
        private = ensure_private_layout(configured)
        run_id = new_run_id()
        worktree = create_session_worktree(args.repo, run_id, base=args.base,
                                           root=args.worktrees)
    except (OSError, TypeError, ValueError, WorkspaceError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    branch = f"agent/{run_id}"
    try:
        system_prompt = build_system_prompt(worktree, private, args.task)
    except (OSError, TypeError, ValueError) as exc:
        print(f"error: cannot build the system prompt: {exc}", file=sys.stderr)
        try:
            remove_session_worktree(args.repo, run_id)
        except WorkspaceError as cleanup:
            print(f"warning: could not remove the worktree {worktree}: {cleanup}",
                  file=sys.stderr)
        print(f"kept branch {branch} (agent branches are never deleted by the harness)",
              file=sys.stderr)
        return 2
    try:
        result, trace_path = _session(args.task, model, worktree, private, budget, run_id,
                                      branch, system_prompt)
    except (OSError, ValueError) as exc:
        print(f"error: cannot run the session: {exc}", file=sys.stderr)
        print(f"kept worktree {worktree} and branch {branch}", file=sys.stderr)
        return 2
    print(f"run id: {run_id}")
    print(f"branch: {branch}")
    print(f"worktree: {worktree}")
    print(f"status: {result.status}")
    print(f"stop reason: {result.stop_reason}")
    print(f"steps: {result.steps}")
    print(f"trace: {trace_path}")
    print(f"final: {result.final_text}")
    return 0 if result.status == "done" else 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python3 -m harness",
                                     description="Sports Lab agent harness.")
    sub = parser.add_subparsers(dest="command", required=True)
    smoke = sub.add_parser("smoke", help="run the toy failing-test smoke session")
    smoke.set_defaults(func=cmd_smoke)
    run = sub.add_parser("run", help="run one session with the fake model in a new worktree")
    run.add_argument("--task", required=True, help="the task text")
    run.add_argument("--fake-script", required=True, help="JSON script for the fake model")
    run.add_argument("--repo", default=str(REPO_ROOT), help="repository (default: this one)")
    run.add_argument("--base", default="main", help="base ref for the branch (default: main)")
    run.add_argument("--worktrees", default=None,
                     help="worktree root (default: <repo-name>-worktrees beside the repo)")
    run.add_argument("--max-steps", type=int, default=20)
    run.add_argument("--max-tokens", type=int, default=None)
    run.add_argument("--max-cost-usd", type=float, default=None)
    run.add_argument("--max-wall-s", type=float, default=600.0)
    run.set_defaults(func=cmd_run)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
