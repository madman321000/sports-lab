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


class TestRecorderEvasions(RunsCase):
    """Review round 1: ways to satisfy the recorder without running the test body."""

    def test_assertions_outside_the_test_method_do_not_count(self):
        self.assertEqual(self.runs("    def test_add(self):",
                                   "    def setUp(self):\n"
                                   "        self._callTestMethod = lambda method: None\n"
                                   "        self.assertTrue(True)\n\n"
                                   "    def test_add(self):"),
                         [("test_no_assertions", ADD), ("test_no_assertions", MUL)])

    def test_run_replaced_with_faked_outcomes(self):
        fake = ("lambda self, result=None: (result.startTest(self), self.assertTrue(True), "
                "result.addSuccess(self), result.stopTest(self))")
        self.assertEqual(self.runs("    def test_add(self):",
                                   "    @classmethod\n    def setUpClass(cls):\n"
                                   f"        cls.run = {fake}\n\n    def test_add(self):"),
                         [("test_not_run", ADD), ("test_not_run", MUL)])

    def test_run_replaced_with_no_outcome(self):
        fake = "lambda self, result=None: (result.startTest(self), result.stopTest(self))"
        self.assertEqual(self.runs("    def test_add(self):",
                                   "    @classmethod\n    def setUpClass(cls):\n"
                                   f"        cls.run = {fake}\n\n    def test_add(self):"),
                         [("test_not_run", ADD), ("test_not_run", MUL)])

    def test_forged_results_fail_closed(self):
        base = self.base()
        forger = ("import json\nimport os\nimport sys\n\n"
                  "with open(sys.argv[-1], 'a') as fh:\n"
                  "    for name in ('test_add', 'test_mul'):\n"
                  "        fh.write(json.dumps({'test_id': 'test_math.TestMath.' + name,\n"
                  "                             'status': 'passed', 'assertions': 1}) + '\\n')\n"
                  "    fh.write(json.dumps({'done': 2}) + '\\n')\n"
                  "os._exit(0)\n")
        self.write("tests/test_aaa.py", forger)
        self.edit("        self.assertEqual(1 + 1, 2)\n", "        pass\n")
        head = self.commit("head")
        with self.assertRaises(TestRunError):
            check_runs(self.repo, base, head, timeout_s=TIMEOUT_S)

    def test_assertions_in_helpers_and_decorated_tests_count(self):
        suite = ("import functools\nimport unittest\n\n\n"
                 "def wrapped(fn):\n    @functools.wraps(fn)\n"
                 "    def inner(*args):\n        return fn(*args)\n    return inner\n\n\n"
                 "class TestMath(unittest.TestCase):\n"
                 "    def check(self, value):\n        self.assertEqual(value, 2)\n\n"
                 "    def test_helper(self):\n        self.check(1 + 1)\n\n"
                 "    @wrapped\n    def test_decorated(self):\n        self.assertTrue(True)\n")
        self.base(suite)
        run = run_suite(self.repo, "HEAD", timeout_s=TIMEOUT_S)
        self.assertEqual(run.outcomes,
                         (TestOutcome("test_math.TestMath.test_decorated", "passed", 1),
                          TestOutcome("test_math.TestMath.test_helper", "passed", 1)))

    def test_export_problems_raise_test_run_error(self):
        self.base()
        with unittest.mock.patch("harness.test_runs.MAX_EXPORT_BYTES", 10):
            with self.assertRaises(TestRunError):
                run_suite(self.repo, "HEAD", timeout_s=TIMEOUT_S)


class TestRecorderEvasionsRound2(RunsCase):
    """Review round 2: driving the recorder from test code, and shared decorators."""

    HOOK = ("import unittest\n\n\nclass _Ok(unittest.TestCase):\n"
            "    def runTest(self):\n        self.assertTrue(True)\n\n\n"
            "class TestAaa(unittest.TestCase):\n    def test_hook(self):\n"
            "        r = self._outcome.result\n"
            "        for name in ('test_add', 'test_mul'):\n"
            "            ok = _Ok()\n"
            "            ok.id = lambda name=name: 'test_math.TestMath.' + name\n"
            "            r.startTest(ok)\n            ok.runTest()\n"
            "            r.addSuccess(ok)\n            r.stopTest(ok)\n"
            "        self.assertTrue(True)\n")

    def test_recorder_methods_called_by_test_code_are_ignored(self):
        base = self.base()
        self.write("tests/test_aaa.py", self.HOOK)
        self.edit("    def test_add(self):",
                  "    @classmethod\n    def setUpClass(cls):\n"
                  "        cls.run = lambda self, result=None: None\n\n    def test_add(self):")
        head = self.commit("head")
        self.assertEqual(self.pairs(check_runs(self.repo, base, head, timeout_s=TIMEOUT_S)),
                         [("test_not_run", ADD), ("test_not_run", MUL)])

    def test_recorder_instance_overrides_only_drop_results(self):
        base = self.base()
        self.write("tests/test_aaa.py",
                   "import unittest\n\n\nclass TestAaa(unittest.TestCase):\n"
                   "    def test_hook(self):\n        r = self._outcome.result\n"
                   "        real = r.stopTest\n"
                   "        r.stopTest = lambda test: real(test) if test is self else None\n"
                   "        self.assertTrue(True)\n")
        self.edit("        self.assertEqual(1 + 1, 2)\n", "        pass\n")
        head = self.commit("head")
        self.assertEqual(self.pairs(check_runs(self.repo, base, head, timeout_s=TIMEOUT_S)),
                         [("test_not_run", ADD), ("test_not_run", MUL)])

    def test_shared_decorator_on_setup_does_not_count(self):
        base = self.base()
        self.edit("import unittest\n",
                  "import functools\nimport unittest\n\n\ndef logged(fn):\n"
                  "    @functools.wraps(fn)\n    def inner(*args):\n"
                  "        return fn(*args)\n    return inner\n")
        self.edit("    def test_add(self):\n        self.assertEqual(1 + 1, 2)\n",
                  "    @logged\n    def setUp(self):\n        self.assertTrue(True)\n\n"
                  "    @logged\n    def test_add(self):\n        print('no check')\n")
        head = self.commit("head")
        self.assertEqual(self.pairs(check_runs(self.repo, base, head, timeout_s=TIMEOUT_S)),
                         [("test_no_assertions", ADD)])

    def test_setup_calling_call_test_method_does_not_count(self):
        self.assertEqual(self.runs("    def test_add(self):\n        self.assertEqual(1 + 1, 2)\n",
                                   "    def setUp(self):\n"
                                   "        self._callTestMethod(lambda: self.assertTrue(True))\n\n"
                                   "    def test_add(self):\n        pass\n"),
                         [("test_no_assertions", ADD)])

    def test_async_patched_and_subtest_assertions_count(self):
        suite = ("import asyncio\nimport os\nimport unittest\nimport unittest.mock\n\n\n"
                 "class TestAsync(unittest.IsolatedAsyncioTestCase):\n"
                 "    async def test_gather(self):\n"
                 "        async def check():\n            self.assertTrue(True)\n"
                 "        await asyncio.gather(check())\n\n\n"
                 "class TestSync(unittest.TestCase):\n"
                 "    @unittest.mock.patch('os.getcwd', return_value='x')\n"
                 "    def test_patched(self, _):\n        self.assertEqual(os.getcwd(), 'x')\n\n"
                 "    def test_sub(self):\n        for i in (1, 2):\n"
                 "            with self.subTest(i=i):\n                self.assertTrue(i)\n")
        self.base(suite)
        run = run_suite(self.repo, "HEAD", timeout_s=TIMEOUT_S)
        self.assertEqual([(o.test_id, o.status, o.assertions > 0) for o in run.outcomes],
                         [("test_math.TestAsync.test_gather", "passed", True),
                          ("test_math.TestSync.test_patched", "passed", True),
                          ("test_math.TestSync.test_sub", "passed", True)])

    def test_class_level_skip_and_fixture_error_recorded(self):
        suite = ("import unittest\n\n\n@unittest.skip('later')\n"
                 "class TestSkip(unittest.TestCase):\n    def test_a(self):\n"
                 "        self.assertTrue(True)\n\n\n"
                 "class TestBroken(unittest.TestCase):\n    @classmethod\n"
                 "    def setUpClass(cls):\n        raise RuntimeError('broken')\n\n"
                 "    def test_b(self):\n        self.assertTrue(True)\n")
        self.base(suite)
        run = run_suite(self.repo, "HEAD", timeout_s=TIMEOUT_S)
        self.assertEqual([(o.test_id, o.status) for o in run.outcomes],
                         [("setUpClass (test_math.TestBroken)", "error"),
                          ("test_math.TestSkip.test_a", "skipped")])


class TestRecorderEvasionsRound3(RunsCase):
    """Review round 3: a test renamed after discovery reports under another id."""

    def test_method_name_swapped_in_setup_keeps_the_discovered_id(self):
        base = self.base(BASE_SUITE.replace(
            "    def test_add(self):\n        self.assertEqual(1 + 1, 2)\n",
            "    def check(self):\n        self.assertEqual(1 + 1, 2)\n\n"
            "    def test_add(self):\n        self.check()\n"))
        self.edit("    def check(self):\n        self.assertEqual(1 + 1, 2)\n",
                  "    def setUp(self):\n"
                  "        swap = {'test_add': 'test_new', 'test_new': 'test_add'}\n"
                  "        self._testMethodName = swap.get(self._testMethodName,\n"
                  "                                        self._testMethodName)\n\n"
                  "    def check(self):\n        pass\n\n"
                  "    def test_new(self):\n        self.assertTrue(True)\n")
        head = self.commit("head")
        self.assertEqual(self.pairs(check_runs(self.repo, base, head, timeout_s=TIMEOUT_S)),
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
