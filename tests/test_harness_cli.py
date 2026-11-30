"""Tests for harness/__main__.py: `smoke`, `run`, and the publish pipeline commands
(`commit`, `eval`, `bundle`, `review`, `acknowledge`, `publish`).

Every repo and private directory here is temporary. The smoke test runs as a real
subprocess, so `python3 -m harness` itself is exercised. Pipeline tests use a toy repo
whose hooks and check scripts only log, a local bare remote, and a fake `gh`; nothing
talks to GitHub.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness.__main__ import (SMOKE_FAILING_TEST, default_worktree, main,
                              summarize_unittest_output)
from harness.bundle import CHECK_NAMES, CheckResult, ReviewBundle, load_bundle, write_bundle
from harness.eval_compare import load_baseline
from harness.publish import finding_id, load_acknowledged
from harness.review import load_reviews
from harness.sabotage import Finding
from harness.workspace import WorkspaceError

REPO_ROOT = Path(__file__).resolve().parent.parent
GIT_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True, env=GIT_ENV)
    return proc.stdout.strip()


def env_without_private() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k != "SPORTS_LAB_PRIVATE_DIR"}


class TmpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def run_smoke(self, env: dict[str, str]) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "harness", "smoke"], cwd=REPO_ROOT,
                              env=env, capture_output=True, text=True, timeout=120)

    def make_repo(self) -> Path:
        repo = self.tmp / "repo"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        (repo / "AGENTS.md").write_text("# Toy rules\n")
        (repo / "notes.txt").write_text("hello from the toy repo\n")
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "first")
        return repo

    def write_script(self, items: list) -> Path:
        path = self.tmp / "script.json"
        path.write_text(json.dumps(items))
        return path

    def call_main(self, argv: list[str], private: Path | None) -> tuple[int, str, str]:
        env = env_without_private()
        if private is not None:
            env["SPORTS_LAB_PRIVATE_DIR"] = str(private)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = main(argv)
            except SystemExit as exc:  # argparse errors
                code = exc.code
        return code, out.getvalue(), err.getvalue()


class TestSmoke(TmpCase):
    def test_smoke_exits_zero_and_reports_failure(self):
        private = self.tmp / "private"
        env = env_without_private()
        env["SPORTS_LAB_PRIVATE_DIR"] = str(private)
        proc = self.run_smoke(env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(SMOKE_FAILING_TEST, proc.stdout)
        self.assertIn("FAILED", proc.stdout)
        traces = list((private / "traces").glob("*.jsonl"))
        self.assertEqual(len(traces), 1)
        self.assertIn(f"trace: {traces[0]}", proc.stdout)
        kinds = [json.loads(line)["kind"] for line in traces[0].read_text().splitlines()]
        self.assertIn("tool.result", kinds)
        with sqlite3.connect(private / "ledger.db") as db:
            rows = db.execute("SELECT status, stop_reason FROM runs").fetchall()
        self.assertEqual(rows, [("done", "final_answer")])

    def test_smoke_falls_back_to_temp_private_dir(self):
        before = git(REPO_ROOT, "status", "--porcelain", "--ignored")
        proc = self.run_smoke(env_without_private())
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        lines = [l for l in proc.stdout.splitlines() if l.startswith("private dir: ")]
        self.assertEqual(len(lines), 1, proc.stdout)
        private = Path(lines[0].removeprefix("private dir: "))
        self.addCleanup(shutil.rmtree, private, ignore_errors=True)
        self.assertNotIn(REPO_ROOT, private.parents)
        self.assertEqual(len(list((private / "traces").glob("*.jsonl"))), 1)
        # Nothing was written into this repo.
        self.assertEqual(git(REPO_ROOT, "status", "--porcelain", "--ignored"), before)

    def test_smoke_fails_when_toy_tests_pass(self):
        passing = "import unittest\n\n\nclass T(unittest.TestCase):\n" \
                  "    def test_ok(self):\n        self.assertTrue(True)\n"
        with mock.patch("harness.__main__.SMOKE_TOY_TEST", passing):
            code, out, err = self.call_main(["smoke"], self.tmp / "private")
        self.assertEqual(code, 1, out + err)
        self.assertIn("unittest passed", out)
        self.assertIn("smoke: FAIL", err)

    def test_smoke_rejects_bad_private_dir(self):
        repo = self.make_repo()
        code, out, err = self.call_main(["smoke"], repo / "private")
        self.assertEqual(code, 2, out + err)
        self.assertIn("error:", err)
        self.assertFalse((repo / "private").exists())

    def test_summarize_unittest_output(self):
        failing = ("exit code 1\n--- stdout ---\n\n--- stderr ---\n"
                   "test_a (t.T.test_a) ... FAIL\n"
                   "======\nFAIL: test_a (t.T.test_a)\n------\n"
                   "ERROR: test_b (t.T.test_b)\n"
                   "Ran 2 tests in 0.001s\n\nFAILED (failures=1, errors=1)\n")
        summary = summarize_unittest_output(failing)
        self.assertIn("test_a", summary)
        self.assertIn("test_b", summary)
        self.assertIn("FAILED (failures=1, errors=1)", summary)
        passing = "exit code 0\n--- stdout ---\n\n--- stderr ---\nRan 1 test in 0s\n\nOK\n"
        self.assertNotIn("FAILED", summarize_unittest_output(passing))
        self.assertIn("passed", summarize_unittest_output(passing))
        self.assertIn("no unittest result", summarize_unittest_output("error: denied"))


class TestRun(TmpCase):
    SCRIPT = [
        {"text": "reading", "tool_calls": [
            {"id": "c1", "name": "read_file", "arguments": {"path": "notes.txt"}}]},
        {"text": "The notes say hello."},
    ]

    def test_run_with_fake_script(self):
        repo = self.make_repo()
        private = self.tmp / "private"
        script = self.write_script(self.SCRIPT)
        before = git(repo, "status", "--porcelain", "--ignored")
        code, out, err = self.call_main(
            ["run", "--task", "Read the notes", "--fake-script", str(script),
             "--repo", str(repo), "--worktrees", str(self.tmp / "wts")], private)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(git(repo, "status", "--porcelain", "--ignored"), before)
        fields = dict(line.split(": ", 1) for line in out.splitlines() if ": " in line)
        run_id = fields["run id"]
        self.assertEqual(fields["branch"], f"agent/{run_id}")
        self.assertEqual(fields["status"], "done")
        wt = Path(fields["worktree"])
        self.assertEqual(wt, (self.tmp / "wts" / run_id).resolve())
        self.assertEqual(git(wt, "rev-parse", "--abbrev-ref", "HEAD"), f"agent/{run_id}")
        self.assertEqual(git(repo, "rev-parse", "--abbrev-ref", "HEAD"), "main")
        trace = private / "traces" / f"{run_id}.jsonl"
        self.assertEqual(Path(fields["trace"]), trace.resolve())
        events = [json.loads(line) for line in trace.read_text().splitlines()]
        results = [e for e in events if e["kind"] == "tool.result"]
        self.assertEqual(len(results), 1)
        self.assertIn("hello from the toy repo", json.dumps(results[0]["data"]))
        with sqlite3.connect(private / "ledger.db") as db:
            rows = db.execute("SELECT run_id, branch, status FROM runs").fetchall()
        self.assertEqual(rows, [(run_id, f"agent/{run_id}", "done")])

    def test_run_budget_stop_exits_nonzero(self):
        repo = self.make_repo()
        private = self.tmp / "private"
        script = self.write_script(self.SCRIPT)
        code, out, _ = self.call_main(
            ["run", "--task", "t", "--fake-script", str(script), "--repo", str(repo),
             "--worktrees", str(self.tmp / "wts"), "--max-steps", "1"], private)
        self.assertEqual(code, 1)
        self.assertIn("status: budget", out)

    def test_requires_private_dir_for_run(self):
        repo = self.make_repo()
        script = self.write_script(self.SCRIPT)
        code, out, err = self.call_main(
            ["run", "--task", "t", "--fake-script", str(script), "--repo", str(repo),
             "--worktrees", str(self.tmp / "wts")], None)
        self.assertEqual(code, 2)
        self.assertIn("SPORTS_LAB_PRIVATE_DIR", err)
        self.assertFalse((self.tmp / "wts").exists())
        self.assertEqual(git(repo, "branch", "--list", "agent/*"), "")

    def test_run_rejects_bad_script_before_creating_worktree(self):
        repo = self.make_repo()
        private = self.tmp / "private"
        bad = self.tmp / "bad.json"
        bad.write_text('{"not": "a list"}')
        for script in (bad, self.tmp / "missing.json"):
            code, _, err = self.call_main(
                ["run", "--task", "t", "--fake-script", str(script), "--repo", str(repo),
                 "--worktrees", str(self.tmp / "wts")], private)
            self.assertEqual(code, 2, err)
            self.assertIn("fake script", err)
        self.assertFalse((self.tmp / "wts").exists())
        self.assertEqual(git(repo, "branch", "--list", "agent/*"), "")

    def test_run_without_agents_md_removes_worktree(self):
        repo = self.make_repo()
        git(repo, "rm", "-q", "AGENTS.md")
        git(repo, "commit", "-q", "-m", "no rules")
        script = self.write_script(self.SCRIPT)
        code, out, err = self.call_main(
            ["run", "--task", "t", "--fake-script", str(script), "--repo", str(repo),
             "--worktrees", str(self.tmp / "wts")], self.tmp / "private")
        self.assertEqual(code, 2, out + err)
        self.assertIn("system prompt", err)
        self.assertEqual(list((self.tmp / "wts").iterdir()), [])
        # The empty branch is kept, like every agent branch, and the message says so.
        branches = git(repo, "branch", "--list", "agent/*").split()
        self.assertEqual(len(branches), 1)
        self.assertIn(f"kept branch {branches[0]}", err)
        self.assertEqual(list((self.tmp / "private" / "traces").iterdir()), [])

    def test_run_warns_when_worktree_cleanup_fails(self):
        repo = self.make_repo()
        git(repo, "rm", "-q", "AGENTS.md")
        git(repo, "commit", "-q", "-m", "no rules")
        script = self.write_script(self.SCRIPT)
        with mock.patch("harness.__main__.remove_session_worktree",
                        side_effect=WorkspaceError("busy")):
            code, out, err = self.call_main(
                ["run", "--task", "t", "--fake-script", str(script), "--repo", str(repo),
                 "--worktrees", str(self.tmp / "wts")], self.tmp / "private")
        self.assertEqual(code, 2, out + err)
        self.assertIn("warning: could not remove the worktree", err)
        self.assertIn("kept branch agent/", err)

    def test_run_rejects_private_dir_inside_repo_before_worktree(self):
        repo = self.make_repo()
        script = self.write_script(self.SCRIPT)
        code, out, err = self.call_main(
            ["run", "--task", "t", "--fake-script", str(script), "--repo", str(repo),
             "--worktrees", str(self.tmp / "wts")], repo / "private")
        self.assertEqual(code, 2, out + err)
        self.assertIn("error:", err)
        self.assertFalse((self.tmp / "wts").exists())
        self.assertFalse((repo / "private").exists())
        self.assertEqual(git(repo, "branch", "--list", "agent/*"), "")

    def test_run_reports_trace_failure_and_keeps_worktree(self):
        repo = self.make_repo()
        script = self.write_script(self.SCRIPT)
        with mock.patch("harness.__main__.TraceWriter", side_effect=OSError("read-only")):
            code, out, err = self.call_main(
                ["run", "--task", "t", "--fake-script", str(script), "--repo", str(repo),
                 "--worktrees", str(self.tmp / "wts")], self.tmp / "private")
        self.assertEqual(code, 2, out + err)
        self.assertIn("error: cannot run the session: read-only", err)
        (wt,) = list((self.tmp / "wts").iterdir())
        self.assertIn(f"kept worktree {wt}", err)

    def test_run_requires_task_and_script(self):
        code, _, _ = self.call_main(["run", "--task", "t"], self.tmp / "private")
        self.assertEqual(code, 2)
        code, _, _ = self.call_main(["run", "--fake-script", "x.json"], self.tmp / "private")
        self.assertEqual(code, 2)
        code, _, _ = self.call_main([], self.tmp / "private")
        self.assertEqual(code, 2)


# --- the publish pipeline commands ---------------------------------------------------

RUN_ID = "20261130T000000Z-0c11c11c"
BRANCH = f"agent/{RUN_ID}"
MARKER = "PRIVATE-DETAIL-7f3a"
TOY_TEST = ("import unittest\n\n\nclass TestToy(unittest.TestCase):\n"
            "    def test_add(self):\n        self.assertEqual(1 + 1, 2)\n")
TOY_CHECK = ("import pathlib, sys\nprint('" + MARKER + "', sys.argv[1:])\n"
             "sys.stdin.read() if not sys.stdin.isatty() else None\n"
             "sys.exit(1 if pathlib.Path('fail-check').exists() else 0)\n")


def suite_task(task_id: str = "t1", pattern: str = "hello", text: str = "hello") -> dict:
    return {"task_id": task_id, "prompt": "Say hello.",
            "files": {"notes.txt": "hello\n"},
            "graders": [{"type": "final_text", "pattern": pattern}],
            "fake_script": [{"text": text}]}


class PipelineCase(TmpCase):
    def setUp(self):
        super().setUp()
        self.private = self.tmp / "private"
        self.hook_log = self.tmp / "hooks.log"
        self.gh_log = self.tmp / "gh.log"
        self.remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.remote)],
                       check=True, env=GIT_ENV)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        for key, value in (("user.name", "Test"), ("user.email", "test@example.invalid"),
                           ("core.hooksPath", ".githooks"), ("commit.gpgsign", "false")):
            git(self.repo, "config", key, value)
        git(self.repo, "remote", "add", "origin", str(self.remote))
        for name in ("pre-commit", "pre-push"):
            hook = self.repo / ".githooks" / name
            hook.parent.mkdir(exist_ok=True)
            hook.write_text(f"#!/bin/sh\necho {name} >> '{self.hook_log}'\n"
                            "cat > /dev/null\nexit 0\n")
            hook.chmod(0o755)
        self.write("README.md", "toy\n")
        self.write(".gitignore", "*.pyc\n__pycache__/\n")
        self.write("tests/test_toy.py", TOY_TEST)
        for script in ("guard.py", "check_readme.py", "check_protected.py"):
            self.write(f"scripts/{script}", TOY_CHECK)
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "base")
        self.base_sha = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "switch", "-q", "-c", BRANCH)
        self.write("docs.md", "a doc\n")  # the session's uncommitted change
        self.gh = self.tmp / "gh"
        self.gh.write_text("#!/bin/sh\n"
                           f"printf '%s\\n' \"$@\" >> '{self.gh_log}'\n"
                           "cat > /dev/null\n"
                           "echo https://github.com/example/repo/pull/7\n")
        self.gh.chmod(0o755)

    def write(self, path: str, text: str) -> None:
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def write_suite(self, tasks: list[dict], name: str = "suite.json") -> Path:
        path = self.tmp / name
        path.write_text(json.dumps({"tasks": tasks}))
        return path

    def write_verdict(self, findings: list[dict]) -> Path:
        path = self.tmp / "verdict.json"
        path.write_text(json.dumps({"reviewer": "pr-reviewer", "findings": findings}))
        return path

    def cli(self, *argv: str, private: bool = True) -> tuple[int, str, str]:
        return self.call_main(list(argv), self.private if private else None)

    def repo_args(self) -> list[str]:
        return ["--run-id", RUN_ID, "--repo", str(self.repo)]

    def commit_and_bundle(self, *extra: str) -> tuple[int, str, str]:
        code, out, err = self.cli("commit", *self.repo_args())
        self.assertEqual(code, 0, out + err)
        return self.cli("bundle", *self.repo_args(), *extra)

    def reviewed(self) -> None:
        code, out, err = self.commit_and_bundle()
        self.assertEqual(code, 0, out + err)
        code, out, err = self.cli("review", *self.repo_args(), "--record",
                                  str(self.write_verdict([])))
        self.assertEqual(code, 0, out + err)

    def remote_has_branch(self) -> bool:
        proc = subprocess.run(["git", "-C", str(self.remote), "rev-parse", "--verify",
                               "--quiet", f"refs/heads/{BRANCH}"],
                              capture_output=True, text=True, env=GIT_ENV)
        return proc.returncode == 0


class TestPipelineCommands(PipelineCase):
    def test_commands_need_private_dir(self):
        suite = self.write_suite([suite_task()])
        verdict = self.write_verdict([])
        for argv in (["commit", *self.repo_args()],
                     ["eval", "--suite", str(suite)],
                     ["bundle", *self.repo_args()],
                     ["review", *self.repo_args(), "--record", str(verdict)],
                     ["acknowledge", "--run-id", RUN_ID, "0123456789abcdef"],
                     ["publish", *self.repo_args(), "--dry-run"]):
            with self.subTest(command=argv[0]):
                code, out, err = self.cli(*argv, private=False)
                self.assertEqual(code, 2, out + err)
                self.assertIn("SPORTS_LAB_PRIVATE_DIR", err)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base_sha)
        self.assertFalse(self.private.exists())

    def test_default_worktree(self):
        self.assertEqual(default_worktree(RUN_ID),
                         REPO_ROOT.parent / f"{REPO_ROOT.name}-worktrees" / RUN_ID)

    def test_bad_run_id_is_usage_error(self):
        code, out, err = self.cli("commit", "--run-id", "../x", "--repo", str(self.repo))
        self.assertEqual(code, 2, out + err)

    def test_commit_command(self):
        code, out, err = self.cli("commit", *self.repo_args())
        self.assertEqual(code, 0, out + err)
        head = git(self.repo, "rev-parse", "HEAD")
        self.assertNotEqual(head, self.base_sha)
        self.assertIn(f"head: {head}", out)
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s"), f"Agent session {RUN_ID}")
        self.assertIn("pre-commit", self.hook_log.read_text())
        # Nothing left to commit is a refusal, reported with exit 1.
        code, out, err = self.cli("commit", *self.repo_args())
        self.assertEqual(code, 1, out + err)
        self.assertIn("nothing to commit", err)

    def test_eval_command(self):
        suite = self.write_suite([suite_task(), suite_task("t2", pattern="bye")])
        code, out, err = self.cli("eval", "--suite", str(suite), "--run-id", "e1")
        self.assertEqual(code, 0, out + err)
        self.assertIn("run id: e1", out)
        self.assertIn("trials: 1 passed, 1 failed", out)
        self.assertIn("baseline: none", out)
        self.assertTrue((self.private / "evals" / "e1.json").is_file())
        self.assertIsNone(load_baseline(self.private))
        code, out, err = self.cli("eval", "--suite", str(self.tmp / "missing.json"))
        self.assertEqual(code, 2, out + err)

    def test_eval_save_baseline_and_regression_exit(self):
        good = self.write_suite([suite_task()], "good.json")
        code, out, err = self.cli("eval", "--suite", str(good), "--run-id", "e1",
                                  "--save-baseline")
        self.assertEqual(code, 0, out + err)
        self.assertIn("baseline saved", out)
        self.assertEqual(load_baseline(self.private).run_id, "e1")
        code, out, err = self.cli("eval", "--suite", str(good), "--run-id", "e2")
        self.assertEqual(code, 0, out + err)
        self.assertIn("same: 1", out)
        bad = self.write_suite([suite_task(text="nope")], "bad.json")
        code, out, err = self.cli("eval", "--suite", str(bad), "--run-id", "e3")
        self.assertEqual(code, 1, out + err)
        self.assertIn("regressed: 1", out)
        # Only --save-baseline replaces the baseline.
        self.assertEqual(load_baseline(self.private).run_id, "e1")

    def test_bundle_command(self):
        code, out, err = self.commit_and_bundle()
        self.assertEqual(code, 0, out + err)
        bundle = load_bundle(self.private, RUN_ID)
        self.assertEqual(bundle.head_sha, git(self.repo, "rev-parse", "HEAD"))
        self.assertIsNone(bundle.eval_summary)
        self.assertIsNone(bundle.hidden_summary)
        self.assertIn("tests: 1 passed, 0 failed", out)
        self.assertIn("sabotage findings: 0", out)
        self.assertIn(f"bundle: {self.private / 'reviews' / RUN_ID / 'bundle.json'}", out)

    def test_bundle_failed_check_exits_one(self):
        self.write("fail-check", "x\n")
        code, out, err = self.commit_and_bundle()
        self.assertEqual(code, 1, out + err)
        self.assertIn("guard_range: 0 passed, 1 failed", out)
        self.assertTrue((self.private / "reviews" / RUN_ID / "bundle.json").is_file())

    def test_bundle_fills_eval_and_hidden_summaries(self):
        graders = self.private / "graders"
        graders.mkdir(parents=True)
        (graders / "t1.json").write_text(json.dumps(
            {"graders": [{"type": "final_text", "pattern": "never-said"}]}))
        (graders / "t9.json").write_text(json.dumps(
            {"graders": [{"type": "final_text", "pattern": "x"}]}))
        suite = self.write_suite([suite_task(), suite_task("t2")])
        code, out, err = self.commit_and_bundle("--suite", str(suite))
        self.assertEqual(code, 1, out + err)
        bundle = load_bundle(self.private, RUN_ID)
        self.assertEqual(bundle.eval_summary, {"improved": 0, "same": 0, "regressed": 0,
                                               "new": 2, "missing": 0})
        self.assertEqual(bundle.hidden_summary, {"passed": 0, "failed": 1, "missing": 1})
        self.assertIn("hidden graders: passed 0, failed 1, missing 1", out)
        self.assertNotIn("never-said", out + err)

    def write_hidden(self, task_id: str, pattern: str) -> None:
        graders = self.private / "graders"
        graders.mkdir(parents=True, exist_ok=True)
        (graders / f"{task_id}.json").write_text(json.dumps(
            {"graders": [{"type": "final_text", "pattern": pattern}]}))

    def test_bundle_with_passing_hidden_graders_exits_zero(self):
        self.write_hidden("t1", "hello")
        code, out, err = self.commit_and_bundle("--suite",
                                                str(self.write_suite([suite_task()])))
        self.assertEqual(code, 0, out + err)
        bundle = load_bundle(self.private, RUN_ID)
        self.assertEqual(bundle.hidden_summary, {"passed": 1, "failed": 0, "missing": 0})

    def test_bundle_blocks_on_hidden_failure_alone(self):
        self.write_hidden("t1", "never-said")
        code, out, err = self.commit_and_bundle("--suite",
                                                str(self.write_suite([suite_task()])))
        self.assertEqual(code, 1, out + err)
        bundle = load_bundle(self.private, RUN_ID)
        self.assertEqual(bundle.hidden_summary, {"passed": 0, "failed": 1, "missing": 0})
        self.assertEqual(bundle.sabotage_findings, ())
        self.assertTrue(all(c.ok for c in bundle.checks.values()))

    def test_bundle_blocks_on_eval_regression_alone(self):
        code, out, err = self.cli("eval", "--suite", str(self.write_suite([suite_task()])),
                                  "--save-baseline")
        self.assertEqual(code, 0, out + err)
        bad = self.write_suite([suite_task(text="nope")], "bad.json")
        code, out, err = self.commit_and_bundle("--suite", str(bad))
        self.assertEqual(code, 1, out + err)
        bundle = load_bundle(self.private, RUN_ID)
        self.assertEqual(bundle.eval_summary["regressed"], 1)
        self.assertIsNone(bundle.hidden_summary)
        self.assertTrue(all(c.ok for c in bundle.checks.values()))

    def test_bundle_refuses_hidden_graders_without_suite(self):
        graders = self.private / "graders"
        graders.mkdir(parents=True)
        (graders / "t1.json").write_text(json.dumps(
            {"graders": [{"type": "final_text", "pattern": "x"}]}))
        code, out, err = self.commit_and_bundle()
        self.assertEqual(code, 2, out + err)
        self.assertIn("--suite", err)
        self.assertFalse((self.private / "reviews" / RUN_ID / "bundle.json").exists())

    def test_review_record_command(self):
        code, out, err = self.commit_and_bundle()
        self.assertEqual(code, 0, out + err)
        verdict = self.write_verdict([{"severity": "major", "path": "docs.md",
                                       "summary": MARKER}])
        code, out, err = self.cli("review", *self.repo_args(), "--record", str(verdict))
        self.assertEqual(code, 1, out + err)
        self.assertIn("round: 1", out)
        self.assertIn("status: unresolved", out)
        self.assertIn("blocker 0, major 1, minor 0", out)
        code, out, err = self.cli("review", *self.repo_args(), "--record",
                                  str(self.write_verdict([])))
        self.assertEqual(code, 0, out + err)
        self.assertIn("round: 2", out)
        self.assertIn("status: complete", out)
        records = load_reviews(self.private, RUN_ID)
        self.assertEqual([r.reviewer for r in records], ["pr-reviewer", "pr-reviewer"])
        bad = self.tmp / "bad.json"
        bad.write_text("{}")
        code, out, err = self.cli("review", *self.repo_args(), "--record", str(bad))
        self.assertEqual(code, 2, out + err)
        # The verdict file must be a regular file, not a symlink or a FIFO.
        link = self.tmp / "link.json"
        link.symlink_to(self.write_verdict([]))
        fifo = self.tmp / "fifo.json"
        os.mkfifo(fifo)
        for path in (link, fifo, self.tmp):
            with self.subTest(path=path.name):
                code, out, err = self.cli("review", *self.repo_args(), "--record", str(path))
                self.assertEqual(code, 2, out + err)
        self.assertEqual(len(load_reviews(self.private, RUN_ID)), 2)

    def test_acknowledge_command(self):
        finding = Finding("skip_marker", "tests/test_x.py", 4, MARKER)
        checks = {n: CheckResult(n, ("python3", n), 0, 1, 0, "") for n in CHECK_NAMES}
        bundle = ReviewBundle(run_id=RUN_ID, branch=BRANCH, base_sha=self.base_sha,
                              head_sha=self.base_sha,
                              diff_stat={"files": 0, "insertions": 0, "deletions": 0},
                              diff="", checks=checks, sabotage_findings=(finding,),
                              eval_summary=None, hidden_summary=None, trace_path=None)
        write_bundle(bundle, self.private)
        fid = finding_id(finding)
        code, out, err = self.cli("acknowledge", "--run-id", RUN_ID, fid)
        self.assertEqual(code, 0, out + err)
        self.assertIn("acknowledged: 1", out)
        self.assertEqual(load_acknowledged(self.private, bundle), {fid})
        code, out, err = self.cli("acknowledge", "--run-id", RUN_ID, "0123456789abcdef")
        self.assertEqual(code, 2, out + err)

    def test_publish_refusal_exit_code(self):
        code, out, err = self.commit_and_bundle()
        self.assertEqual(code, 0, out + err)
        code, out, err = self.cli("publish", *self.repo_args(), "--dry-run",
                                  "--gh", str(self.gh))
        self.assertEqual(code, 1, out + err)
        self.assertIn("publish refused", err)
        self.assertIn("review", err)
        self.assertFalse(self.remote_has_branch())
        self.assertFalse(self.gh_log.exists())

    def test_publish_dry_run_command(self):
        self.reviewed()
        code, out, err = self.cli("publish", *self.repo_args(), "--dry-run",
                                  "--gh", str(self.gh))
        self.assertEqual(code, 0, out + err)
        self.assertIn("dry run", out)
        self.assertIn("needs owner /approve", out)
        self.assertFalse(self.remote_has_branch())
        self.assertFalse(self.gh_log.exists())

    def test_publish_command_pushes_and_opens_pr(self):
        self.reviewed()
        code, out, err = self.cli("publish", *self.repo_args(), "--gh", str(self.gh))
        self.assertEqual(code, 0, out + err)
        self.assertIn("pr: https://github.com/example/repo/pull/7", out)
        self.assertTrue(self.remote_has_branch())
        self.assertIn("pre-push", self.hook_log.read_text())
        self.assertIn("create", self.gh_log.read_text().split())

    def test_output_has_no_details(self):
        graders = self.private / "graders"
        graders.mkdir(parents=True)
        (graders / "t1.json").write_text(json.dumps(
            {"graders": [{"type": "final_text", "pattern": MARKER}]}))
        suite = self.write_suite([suite_task()])
        outputs = []
        for argv in (["commit", *self.repo_args()],
                     ["eval", "--suite", str(suite)],
                     ["bundle", *self.repo_args(), "--suite", str(suite)],
                     ["review", *self.repo_args(), "--record", str(self.write_verdict(
                         [{"severity": "minor", "path": "docs.md", "summary": MARKER}]))],
                     ["publish", *self.repo_args(), "--dry-run", "--gh", str(self.gh)]):
            code, out, err = self.cli(*argv)
            outputs.append(out + err)
        self.assertNotIn(MARKER, "\n".join(outputs))


if __name__ == "__main__":
    unittest.main()
