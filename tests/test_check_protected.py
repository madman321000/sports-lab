"""Tests for scripts/check_protected.py (the CI protected-paths check)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "check_protected.py"
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import check_protected  # noqa: E402


class TestProtectedHits(unittest.TestCase):
    def test_protected(self):
        for path in [".github/workflows/ci.yml", ".githooks/pre-commit", "scripts/guard.py",
                     "scripts/check_readme.py", "scripts/check_protected.py", ".gitignore",
                     "AGENTS.md", "CLAUDE.md", ".claude/commands/next.md"]:
            with self.subTest(path=path):
                self.assertEqual(check_protected.protected_hits([path]), [path])

    def test_not_protected(self):
        for path in ["README.md", "PLAN.md", "harness/loop.py", "scripts/other.py",
                     "docs/AGENTS.md", "github/x", ".github", "CLAUDE.md.bak", "tests/test_x.py"]:
            with self.subTest(path=path):
                self.assertEqual(check_protected.protected_hits([path]), [])


class TestEvalProtection(unittest.TestCase):
    def test_research_eval_protected(self):
        for path in ["research/eval/walkforward.py", "research/eval/baselines.py",
                     "research/eval/__init__.py", "research/eval/new_module.py",
                     "tests/fixtures/nfl/player_week.csv",
                     "tests/test_research_leakage.py", "tests/test_research_walkforward.py",
                     "tests/test_research_baselines.py"]:
            with self.subTest(path=path):
                self.assertEqual(check_protected.protected_hits([path]), [path])

    def test_research_editable_paths_not_protected(self):
        for path in ["research/__main__.py", "research/nfl/sources.py",
                     "research/experiments/x.py", "research/evaluation.py",
                     "tests/test_research_cli.py", "tests/fixtures/other.csv"]:
            with self.subTest(path=path):
                self.assertEqual(check_protected.protected_hits([path]), [])

    def test_m0b_gate_modules_protected(self):
        for name in ["evals", "eval_compare", "sabotage", "test_runs", "_test_recorder",
                     "bundle", "review", "publish"]:
            path = f"harness/{name}.py"
            with self.subTest(path=path):
                self.assertEqual(check_protected.protected_hits([path]), [path])

    def test_harness_policy_refuses_writes_to_new_entries(self):
        sys.path.insert(0, str(REPO_ROOT))
        from harness.policy import ApprovalMode, Policy
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            p = Policy(ws, ("*",), ("*",), [], ApprovalMode.DENY, private_dir=Path(tmp) / "private")
            for path in ["research/eval/walkforward.py", "Research/Eval/x.py",
                         "tests/fixtures/nfl/a.csv", "tests/Test_Research_Leakage.py",
                         "harness/publish.py", "HARNESS/Sabotage.py"]:
                with self.subTest(path=path):
                    self.assertFalse(p.check_write(path).allowed)
            for path in ["research/nfl/x.py", "research/experiments/x.py", "harness/loop.py"]:
                with self.subTest(path=path):
                    self.assertTrue(p.check_write(path).allowed)

    def test_research_eval_needs_label(self):
        env = dict(os.environ, LABELS_JSON="[]")
        res = subprocess.run([sys.executable, str(SCRIPT)],
                             input="research/eval/walkforward.py\n", text=True, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(res.returncode, 1, res.stdout)


class TestCli(unittest.TestCase):
    def run_check(self, paths, labels):
        env = dict(os.environ, LABELS_JSON=json.dumps(labels))
        return subprocess.run([sys.executable, str(SCRIPT)], input="\n".join(paths) + "\n",
                              text=True, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def test_fails_on_protected_without_label(self):
        res = self.run_check(["README.md", ".github/workflows/ci.yml"], ["docs"])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn(".github/workflows/ci.yml", res.stdout)
        self.assertIn(check_protected.LABEL, res.stdout)

    def test_passes_on_protected_with_label(self):
        res = self.run_check([".github/workflows/ci.yml"], [check_protected.LABEL])
        self.assertEqual(res.returncode, 0, res.stdout)

    def test_passes_without_protected(self):
        res = self.run_check(["README.md", "harness/x.py"], [])
        self.assertEqual(res.returncode, 0, res.stdout)

    def test_bad_labels_json_fails_closed(self):
        env = dict(os.environ, LABELS_JSON="not json")
        res = subprocess.run([sys.executable, str(SCRIPT)], input=".gitignore\n", text=True,
                             env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(res.returncode, 1, res.stdout)


if __name__ == "__main__":
    unittest.main()
