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

The publish pipeline commands (`docs/specs/m0b-cli.md`), run by the owner, never by
an agent: `commit` (commit the session through the hooks), `eval --suite FILE` (run
a suite, save the report, compare with the baseline; `--save-baseline` is the only
way to replace the baseline), `bundle` (build and store the review bundle; with
`--suite` it also runs the suite's own graders and, separately, the hidden graders,
and stores their count summaries; it refuses when hidden graders exist and no suite is
given), `review --record FILE` (record a reviewer's verdict file for the bundle's
head), `acknowledge` (the owner acknowledges sabotage findings by id), and `publish`
(push the reviewed head and open the PR, or `--dry-run`). Each needs
`$SPORTS_LAB_PRIVATE_DIR` and prints only paths, ids, and counts, never grade
details, check output, or review text. Exit codes: 0 success, 1 the step ran but its
result blocks publishing (or `commit` or `publish` refused, with every reason), 2 usage
or setup error. `--repo`
defaults to the session worktree `<repo-name>-worktrees/<run-id>` beside this repo.

No real model client exists yet; every command uses test doubles and no network,
except `publish`, which pushes and runs `gh`.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

from harness.budget import Budget
from harness.bundle import BundleError, build_bundle, load_bundle, write_bundle
from harness.context import build_system_prompt
from harness.eval_compare import compare, load_baseline, load_hidden_graders, save_baseline
from harness.evals import EvalReport, run_eval, save_report
from harness.ledger import Ledger
from harness.llm import FakeModel, Message, ModelResponse, ToolCall, Usage
from harness.loop import SessionResult, run_session
from harness.policy import ApprovalMode, Policy
from harness.publish import PublishError, acknowledge, commit_session, finding_id, publish
from harness.review import (MAX_RECORD_BYTES, ReviewError, parse_findings, record_review,
                            review_status)
from harness.sabotage import SabotageError
from harness.suite import load_suite, suite_model_factory
from harness.test_runs import TestRunError
from harness.tools import ToolRegistry, builtin_tools
from harness.trace import TraceWriter
from harness.workspace import (
    WorkspaceError,
    _check_run_id,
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


# --- the publish pipeline commands (owner only) ---------------------------------------


class UsageError(Exception):
    """A usage or setup error: exit 2."""


def default_worktree(run_id: str) -> Path:
    """The session worktree `run` makes by default: `<repo-name>-worktrees/<run-id>`."""
    return REPO_ROOT.parent / f"{REPO_ROOT.name}-worktrees" / run_id


def _private() -> Path:
    configured = os.environ.get(PRIVATE_ENV)
    if not configured:
        raise UsageError(f"{PRIVATE_ENV} must be set")
    return ensure_private_layout(configured)


def _run_id(args: argparse.Namespace) -> str:
    return _check_run_id(args.run_id)


def _repo(args: argparse.Namespace) -> Path:
    return Path(args.repo) if args.repo else default_worktree(_run_id(args))


def _budget(args: argparse.Namespace) -> Budget:
    return Budget(max_steps=args.max_steps, max_tokens=None, max_cost_usd=None,
                  max_wall_s=args.max_wall_s)


def _counts(summary: dict[str, int]) -> str:
    return ", ".join(f"{k}: {v}" for k, v in summary.items())


def _trials(report: EvalReport) -> tuple[int, int]:
    return report.total_passes, report.total_trials - report.total_passes


def cmd_commit(args: argparse.Namespace) -> int:
    _private()
    head = commit_session(_repo(args), _run_id(args), args.message)
    print(f"branch: agent/{args.run_id}")
    print(f"head: {head}")
    return 0


def cmd_eval(args: argparse.Namespace) -> int:
    private = _private()
    tasks = load_suite(args.suite)
    report = run_eval([t.to_eval_task() for t in tasks], suite_model_factory(tasks),
                      budget=_budget(args), private_dir=private, run_id=args.run_id)
    path = save_report(report, private)
    passed, failed = _trials(report)
    print(f"run id: {report.run_id}")
    print(f"report: {path}")
    print(f"trials: {passed} passed, {failed} failed")
    baseline = load_baseline(private)
    ok = True
    if baseline is None:
        print("baseline: none")
    else:
        comparison = compare(report, baseline)
        ok = comparison.ok
        print(f"against baseline {baseline.run_id}: {_counts(comparison.counts())}")
    if args.save_baseline:
        save_baseline(report, private)
        print(f"baseline saved: {report.run_id}")
    return 0 if ok else 1


def _suite_summaries(suite: str, private: Path, budget: Budget,
                     hidden: dict) -> tuple[dict[str, int], dict[str, int] | None]:
    tasks = load_suite(suite)
    factory = suite_model_factory(tasks)
    report = run_eval([t.to_eval_task() for t in tasks], factory, budget=budget,
                      private_dir=private)
    save_report(report, private)
    baseline = load_baseline(private) or EvalReport(run_id="none", tasks=())
    eval_summary = compare(report, baseline).counts()
    print(f"eval run: {report.run_id}")
    if not hidden:
        return eval_summary, None
    by_id = {t.task_id.casefold(): t for t in tasks}
    hidden_tasks = [by_id[tid.casefold()].to_eval_task(graders=graders)
                    for tid, graders in hidden.items() if tid.casefold() in by_id]
    missing = sum(1 for tid in hidden if tid.casefold() not in by_id)
    passed = failed = 0
    if hidden_tasks:
        hidden_report = run_eval(hidden_tasks, factory, budget=budget, private_dir=private)
        save_report(hidden_report, private)
        passed, failed = _trials(hidden_report)
        print(f"hidden run: {hidden_report.run_id}")
    return eval_summary, {"passed": passed, "failed": failed, "missing": missing}


def cmd_bundle(args: argparse.Namespace) -> int:
    private = _private()
    run_id = _run_id(args)
    hidden = load_hidden_graders(private)
    if hidden and not args.suite:
        raise UsageError("hidden graders exist; pass --suite so they run before publishing")
    eval_summary = hidden_summary = None
    if args.suite:
        eval_summary, hidden_summary = _suite_summaries(args.suite, private, _budget(args),
                                                        hidden)
    bundle = build_bundle(_repo(args), run_id, args.base, private,
                          eval_summary=eval_summary, hidden_summary=hidden_summary)
    path = write_bundle(bundle, private)
    print(f"bundle: {path}")
    print(f"head: {bundle.head_sha}")
    print(f"files changed: {bundle.diff_stat.get('files', 0)}")
    for check in bundle.checks.values():
        print(f"{check.name}: {check.passed} passed, {check.failed} failed"
              f"{'' if check.exit_code == 0 else f' (exit {check.exit_code})'}")
    print(f"sabotage findings: {len(bundle.sabotage_findings)}")
    for finding in bundle.sabotage_findings:
        print(f"  {finding_id(finding)} {finding.kind} {finding.path}:{finding.line or 0}")
    blocked = (not all(c.ok for c in bundle.checks.values())
               or bool(bundle.sabotage_findings))
    if eval_summary is not None:
        print(f"eval against baseline: {_counts(eval_summary)}")
        blocked |= any(eval_summary.get(k) for k in ("regressed", "missing"))
    if hidden_summary is not None:
        print("hidden graders: " + ", ".join(f"{k} {v}" for k, v in hidden_summary.items()))
        blocked |= any(hidden_summary.get(k) for k in ("failed", "regressed", "missing"))
    return 1 if blocked else 0


class VerdictReviewer:
    """A reviewer whose findings were already written to a verdict file."""

    def __init__(self, name: str, findings: list) -> None:
        self.name = name
        self.findings = list(findings)

    def review(self, bundle: Any, worktree: Path) -> list:
        return list(self.findings)


def _read_verdict(path: str) -> str:
    """A verdict file: a regular file (no symlink, FIFO, or device), size-capped, UTF-8."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_RECORD_BYTES:
        os.close(fd)
        raise ValueError(f"the verdict must be a regular file of at most {MAX_RECORD_BYTES} "
                         f"bytes: {path}")
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(MAX_RECORD_BYTES + 1)
    if len(data) > MAX_RECORD_BYTES:
        raise ValueError(f"the verdict is larger than {MAX_RECORD_BYTES} bytes: {path}")
    return data.decode("utf-8")


def cmd_review(args: argparse.Namespace) -> int:
    private = _private()
    run_id = _run_id(args)
    name, findings = parse_findings(_read_verdict(args.record))
    bundle = load_bundle(private, run_id)
    record = record_review(bundle, VerdictReviewer(name, findings), worktree=_repo(args),
                           private_dir=private)
    status = review_status(bundle, bundle.head_sha, private_dir=private)
    print(f"round: {record.round}")
    print(f"head: {record.head_sha}")
    print(f"findings: blocker {status.blockers}, major {status.majors}, "
          f"minor {status.minors}")
    print(f"status: {status.state}")
    return 0 if status.complete else 1


def cmd_acknowledge(args: argparse.Namespace) -> int:
    private = _private()
    bundle = load_bundle(private, _run_id(args))
    path = acknowledge(bundle, args.finding_ids, private_dir=private)
    print(f"acknowledged: {len(set(args.finding_ids))} for head {bundle.head_sha}")
    print(f"file: {path}")
    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    private = _private()
    result = publish(_repo(args), _run_id(args), private, gh=args.gh, base=args.base,
                     dry_run=args.dry_run)
    print(f"branch: {result.branch}")
    print(f"head: {result.head_sha}")
    if result.dry_run:
        print("dry run: nothing pushed, no PR opened")
        print(f"would push: {' '.join(result.push_argv)}")
        print(f"title: {result.title}")
        print(result.body)
    else:
        print(f"pr: {result.pr_url}")
    return 0


def _pipeline(func: Any) -> Any:
    def run(args: argparse.Namespace) -> int:
        try:
            return func(args)
        except PublishError as exc:  # commit or publish refused: every reason, exit 1
            print(str(exc), file=sys.stderr)
            return 1
        except (UsageError, BundleError, ReviewError, SabotageError, TestRunError,
                WorkspaceError, OSError, ValueError, sqlite3.Error) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    return run


def _add_pipeline(sub: Any) -> None:
    def with_repo(p: argparse.ArgumentParser) -> None:
        p.add_argument("--run-id", required=True, help="the session's run id")
        p.add_argument("--repo", default=None,
                       help="the session worktree (default: <repo-name>-worktrees/<run-id>)")

    def with_budget(p: argparse.ArgumentParser) -> None:
        p.add_argument("--max-steps", type=int, default=20)
        p.add_argument("--max-wall-s", type=float, default=600.0)

    p = sub.add_parser("commit", help="commit the session on agent/<run-id> through the hooks")
    with_repo(p)
    p.add_argument("--message", default=None, help="one short sanitized line (default: template)")
    p.set_defaults(func=_pipeline(cmd_commit))

    p = sub.add_parser("eval", help="run an eval suite and compare it with the baseline")
    p.add_argument("--suite", required=True, help="the suite JSON file")
    p.add_argument("--run-id", default=None, help="the report's run id (default: new)")
    p.add_argument("--save-baseline", action="store_true",
                   help="store this report as the baseline (owner only)")
    with_budget(p)
    p.set_defaults(func=_pipeline(cmd_eval))

    p = sub.add_parser("bundle", help="build and store the review bundle")
    with_repo(p)
    p.add_argument("--base", default="main", help="base branch (default: main)")
    p.add_argument("--suite", default=None, help="suite to run with the visible and hidden graders")
    with_budget(p)
    p.set_defaults(func=_pipeline(cmd_bundle))

    p = sub.add_parser("review", help="record a reviewer's verdict for the bundle's head")
    with_repo(p)
    p.add_argument("--record", required=True,
                   help='verdict JSON: {"reviewer": NAME, "findings": [...]}')
    p.set_defaults(func=_pipeline(cmd_review))

    p = sub.add_parser("acknowledge", help="acknowledge sabotage findings by id (owner only)")
    p.add_argument("--run-id", required=True)
    p.add_argument("finding_ids", nargs="+", metavar="FINDING_ID")
    p.set_defaults(func=_pipeline(cmd_acknowledge))

    p = sub.add_parser("publish", help="push the reviewed head and open the PR")
    with_repo(p)
    p.add_argument("--base", default="main", help="base branch (default: main)")
    p.add_argument("--dry-run", action="store_true", help="refuse or print; push nothing")
    p.add_argument("--gh", default="gh", help=argparse.SUPPRESS)
    p.set_defaults(func=_pipeline(cmd_publish))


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
    _add_pipeline(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
