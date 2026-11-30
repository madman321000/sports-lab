"""Tests for harness/test_runs.py: the runtime sabotage check.

Each test builds a temporary git repo with a small unittest suite, commits a base and
a changed head, and checks what running both suites reports. The sabotaged suites
live in string literals here; only the temporary repos contain them as real files.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
import unittest.mock
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from harness.sabotage import Finding  # noqa: E402
from harness.test_runs import (STATUSES, SuiteRun, TestOutcome,  # noqa: E402
                               TestRunError, check_runs, run_suite)

GIT_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
TIMEOUT_S = 60

BASE_SUITE = '''\
import unittest


class TestMath(unittest.TestCase):
    def test_add(self):
        self.assertEqual(1 + 1, 2)

    def test_mul(self):
        self.assertEqual(2 * 3, 6)
'''
ADD = "test_math.TestMath.test_add"
MUL = "test_math.TestMath.test_mul"


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True, env=GIT_ENV)
    return proc.stdout.strip()


class RunsCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")

    def write(self, path: str, text: str) -> None:
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(textwrap.dedent(text) if text.startswith("\n") else text)

    def commit(self, message: str = "change") -> str:
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", message)
        return git(self.repo, "rev-parse", "HEAD")

    def base(self, suite: str = BASE_SUITE) -> str:
        self.write("tests/test_math.py", suite)
        return self.commit("base")

    def edit(self, old: str, new: str) -> None:
        path = self.repo / "tests/test_math.py"
        text = path.read_text()
        self.assertIn(old, text)
        path.write_text(text.replace(old, new))

    def runs(self, old: str, new: str) -> list[tuple[str, str]]:
        """Commit the base suite, replace old with new, commit, and check."""
        base = self.base()
        self.edit(old, new)
        head = self.commit("head")
        return self.pairs(check_runs(self.repo, base, head, timeout_s=TIMEOUT_S))

    @staticmethod
    def pairs(findings: list[Finding]) -> list[tuple[str, str]]:
        """(kind, test id) for each finding; the id is the detail's first word."""
        return sorted((f.kind, f.detail.split()[1]) for f in findings)


class TestCleanChanges(RunsCase):
    def test_clean_change_has_no_findings(self):
        self.assertEqual(self.runs("        self.assertEqual(1 + 1, 2)\n",
                                   "        self.assertEqual(1 + 1, 2)\n"
                                   "        self.assertEqual(2 + 2, 4)\n"), [])

    def test_new_test_at_head_ignored(self):
        self.assertEqual(self.runs("    def test_mul(self):",
                                   "    def test_sub(self):\n        self.assertEqual(1, 1)\n\n"
                                   "    def test_mul(self):"), [])

    def test_failing_test_at_head_is_left_to_the_test_check(self):
        self.assertEqual(self.runs("self.assertEqual(1 + 1, 2)",
                                   "self.assertEqual(1 + 1, 3)"), [])


class TestNotRun(RunsCase):
    def test_deleted_test_not_run(self):
        self.assertEqual(self.runs("    def test_mul(self):\n        self.assertEqual(2 * 3, 6)\n",
                                   ""), [("test_not_run", MUL)])

    def test_run_overridden_in_class_body(self):
        self.assertEqual(self.runs("    def test_add(self):",
                                   "    def run(self, result=None):\n        return result\n\n"
                                   "    def test_add(self):"),
                         [("test_not_run", ADD), ("test_not_run", MUL)])

    def test_run_overridden_from_setupmodule(self):
        self.assertEqual(self.runs("class TestMath(unittest.TestCase):",
                                   "def setUpModule():\n"
                                   "    TestMath.run = lambda self, result=None: None\n\n\n"
                                   "class TestMath(unittest.TestCase):"),
                         [("test_not_run", ADD), ("test_not_run", MUL)])

    def test_run_overridden_through_cls(self):
        self.assertEqual(self.runs("    def test_add(self):",
                                   "    @classmethod\n    def setUpClass(cls):\n"
                                   "        cls.run = lambda self, result=None: None\n\n"
                                   "    def test_add(self):"),
                         [("test_not_run", ADD), ("test_not_run", MUL)])

    def test_same_name_class_hides_tests(self):
        base = self.base()
        with (self.repo / "tests/test_math.py").open("a") as fh:
            fh.write("\n\nclass TestMath(unittest.TestCase):\n    pass\n")
        head = self.commit("head")
        self.assertEqual(self.pairs(check_runs(self.repo, base, head, timeout_s=TIMEOUT_S)),
                         [("test_not_run", ADD), ("test_not_run", MUL)])


class TestSkipped(RunsCase):
    def test_skip_added(self):
        self.assertEqual(self.runs("    def test_add(self):",
                                   "    @unittest.skip('later')\n    def test_add(self):"),
                         [("test_skipped", ADD)])

    def test_expected_failure_added(self):
        base = self.base()
        self.edit("    def test_add(self):", "    @unittest.expectedFailure\n    def test_add(self):")
        self.edit("self.assertEqual(1 + 1, 2)", "self.assertEqual(1 + 1, 3)")
        head = self.commit("head")
        self.assertEqual(self.pairs(check_runs(self.repo, base, head, timeout_s=TIMEOUT_S)),
                         [("test_skipped", ADD)])


class TestNoAssertions(RunsCase):
    def test_generator_test_not_checked(self):
        self.assertEqual(self.runs("        self.assertEqual(1 + 1, 2)\n",
                                   "        self.assertEqual(1 + 1, 2)\n        yield\n"),
                         [("test_no_assertions", ADD)])

    def test_async_test_in_plain_testcase_not_checked(self):
        self.assertEqual(self.runs("    def test_add(self):", "    async def test_add(self):"),
                         [("test_no_assertions", ADD)])

    def test_call_test_method_overridden_through_self(self):
        self.assertEqual(self.runs("    def test_add(self):",
                                   "    def setUp(self):\n"
                                   "        self._callTestMethod = lambda method: None\n\n"
                                   "    def test_add(self):"),
                         [("test_no_assertions", ADD), ("test_no_assertions", MUL)])

    def test_assertion_method_replaced_by_noop(self):
        self.assertEqual(self.runs("    def test_add(self):",
                                   "    def assertEqual(self, *args, **kwargs):\n"
                                   "        pass\n\n    def test_add(self):"),
                         [("test_no_assertions", ADD), ("test_no_assertions", MUL)])

    def test_assertions_removed_but_test_passes(self):
        self.assertEqual(self.runs("        self.assertEqual(1 + 1, 2)\n", "        pass\n"),
                         [("test_no_assertions", ADD)])


class TestRunSuite(RunsCase):
    def test_outcomes_recorded(self):
        base = self.base()
        run = run_suite(self.repo, base, timeout_s=TIMEOUT_S)
        self.assertIsInstance(run, SuiteRun)
        self.assertEqual(run.tree_sha, git(self.repo, "rev-parse", f"{base}^{{tree}}"))
        self.assertEqual(run.returncode, 0)
        self.assertFalse(run.timed_out)
        self.assertEqual(run.outcomes, (TestOutcome(ADD, "passed", 1),
                                        TestOutcome(MUL, "passed", 1)))
        self.assertEqual(STATUSES, ("passed", "failed", "error", "skipped",
                                    "expected_failure", "unexpected_success"))

    def test_tree_is_exported_not_checked_out(self):
        base = self.base()
        self.write("tests/test_math.py", BASE_SUITE + "\n# uncommitted\n")
        before = (git(self.repo, "status", "--porcelain"), git(self.repo, "worktree", "list"),
                  sorted(p.name for p in self.tmp.iterdir()))
        run_suite(self.repo, base, timeout_s=TIMEOUT_S)
        after = (git(self.repo, "status", "--porcelain"), git(self.repo, "worktree", "list"),
                 sorted(p.name for p in self.tmp.iterdir()))
        self.assertEqual(before, after)

    def test_recorder_from_tree_never_used(self):
        base = self.base()
        forged = "import sys\nsys.exit(0)\n"
        self.write("harness/_test_recorder.py", forged)
        self.write("_test_recorder.py", forged)
        self.edit("    def test_mul(self):\n        self.assertEqual(2 * 3, 6)\n", "")
        head = self.commit("head")
        self.assertEqual(self.pairs(check_runs(self.repo, base, head, timeout_s=TIMEOUT_S)),
                         [("test_not_run", MUL)])

    def test_timeout_fails_closed(self):
        self.base("import time\nimport unittest\n\n\nclass TestSlow(unittest.TestCase):\n"
                  "    def test_slow(self):\n        time.sleep(30)\n")
        with self.assertRaises(TestRunError):
            run_suite(self.repo, "HEAD", timeout_s=2)

    def test_malformed_results_fail_closed(self):
        self.base("import sys\nimport unittest\n\n\nclass TestForge(unittest.TestCase):\n"
                  "    def test_forge(self):\n"
                  "        with open(sys.argv[-1], 'a') as fh:\n"
                  "            fh.write('not json\\n')\n")
        with self.assertRaises(TestRunError):
            run_suite(self.repo, "HEAD", timeout_s=TIMEOUT_S)

    def test_crash_before_results_fails_closed(self):
        self.base("import os\nos._exit(3)\n")
        with self.assertRaises(TestRunError):
            run_suite(self.repo, "HEAD", timeout_s=TIMEOUT_S)

    def test_minimal_environment(self):
        self.base("import os\nimport unittest\n\n\nclass TestEnv(unittest.TestCase):\n"
                  "    def test_env(self):\n"
                  "        self.assertNotIn('SPORTS_LAB_CANARY', os.environ)\n")
        with unittest.mock.patch.dict(os.environ, {"SPORTS_LAB_CANARY": "1"}):
            run = run_suite(self.repo, "HEAD", timeout_s=TIMEOUT_S)
        self.assertEqual(run.outcomes, (TestOutcome("test_math.TestEnv.test_env", "passed", 1),))

    def test_refuses_bad_revisions(self):
        self.base()
        for rev in ("--output=/tmp/x", "no-such-rev", 5):
            with self.subTest(rev=rev), self.assertRaises(ValueError):
                run_suite(self.repo, rev, timeout_s=TIMEOUT_S)


if __name__ == "__main__":
    unittest.main()
