"""Tests for harness/__main__.py: `python3 -m harness smoke` and `python3 -m harness run`.

Every repo and private directory here is temporary. The smoke test runs as a real
subprocess, so `python3 -m harness` itself is exercised.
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

from harness.__main__ import SMOKE_FAILING_TEST, main, summarize_unittest_output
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


if __name__ == "__main__":
    unittest.main()
