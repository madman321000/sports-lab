"""Tests for harness/bundle.py: the local review bundle.

Each test builds a temporary git repo with a tiny unittest suite and toy copies of the
check scripts (they print their arguments and standard input, and fail when a marker
file is committed), puts a commit on `agent/<run-id>`, and builds a bundle from it.
Bundles are written only to temporary private directories.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from harness.bundle import (CHECK_NAMES, BundleError, CheckResult,  # noqa: E402
                            ReviewBundle, build_bundle, bundle_dir, load_bundle,
                            parse_unittest_counts, write_bundle)
from harness.sabotage import Finding  # noqa: E402
from harness.tools import CommandOutcome  # noqa: E402
from harness.workspace import PRIVATE_LAYOUT, ensure_private_layout  # noqa: E402

GIT_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
RUN_ID = "20261129T000000Z-0a1b2c3d"
BRANCH = f"agent/{RUN_ID}"
TIMEOUT_S = 60

TOY_TEST = '''\
import unittest


class TestToy(unittest.TestCase):
    def test_add(self):
        self.assertEqual(1 + 1, 2)
'''
FAILING_TEST = '''\
import unittest


class TestMore(unittest.TestCase):
    def test_wrong(self):
        self.assertEqual(1 + 1, 3)
'''


def toy_script(name: str) -> str:
    return (f"import pathlib, sys\n"
            f"print('toy-{name}', sys.argv[1:])\n"
            f"if {name == 'protected'}:\n"
            f"    print('stdin:', sys.stdin.read().split())\n"
            f"sys.exit(1 if pathlib.Path('fail-{name}').exists() else 0)\n")


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True, env=GIT_ENV)
    return proc.stdout.strip()


class BundleCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.private = self.tmp / "private"
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        self.write("README.md", "toy\n")
        self.write("tests/test_toy.py", TOY_TEST)
        for name in ("guard", "readme", "protected"):
            script = {"guard": "guard.py", "readme": "check_readme.py",
                      "protected": "check_protected.py"}[name]
            self.write(f"scripts/{script}", toy_script(name))
        self.base_sha = self.commit("base")
        git(self.repo, "switch", "-q", "-c", BRANCH)

    def write(self, path: str, text: str) -> None:
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit(self, message: str = "change") -> str:
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", message)
        return git(self.repo, "rev-parse", "HEAD")

    def build(self, **kwargs) -> ReviewBundle:
        kwargs.setdefault("timeout_s", TIMEOUT_S)
        return build_bundle(self.repo, RUN_ID, "main", self.private, **kwargs)

    def head_with_docs(self) -> str:
        self.write("docs.md", "a doc\n")
        return self.commit("add a doc")


class TestBuildBundle(BundleCase):
    def test_bundle_runs_all_checks(self):
        head = self.head_with_docs()
        bundle = self.build()
        self.assertEqual(bundle.run_id, RUN_ID)
        self.assertEqual(bundle.branch, BRANCH)
        self.assertEqual(bundle.base_sha, self.base_sha)
        self.assertEqual(bundle.head_sha, head)
        self.assertEqual(tuple(bundle.checks), CHECK_NAMES)
        self.assertEqual(CHECK_NAMES, ("tests", "guard_range", "guard_tree", "readme",
                                       "protected"))
        for name, check in bundle.checks.items():
            self.assertIsInstance(check, CheckResult)
            self.assertEqual(check.name, name)
            self.assertEqual(check.exit_code, 0, (name, check.output))
            self.assertTrue(check.ok, name)
        self.assertTrue(bundle.checks_ok)
        self.assertEqual((bundle.checks["tests"].passed, bundle.checks["tests"].failed), (1, 0))
        self.assertIn("test_add", bundle.checks["tests"].output)
        self.assertIn(f"--range={self.base_sha}..{head}", bundle.checks["guard_range"].output)
        tree = bundle.checks["guard_tree"].output
        self.assertIn("--no-secret-scan", tree)
        for path in ("docs.md", "README.md", "tests/test_toy.py"):
            self.assertIn(path, tree)
        self.assertIn("toy-readme", bundle.checks["readme"].output)
        self.assertIn("stdin: ['docs.md']", bundle.checks["protected"].output)
        self.assertEqual(bundle.diff_stat, {"files": 1, "insertions": 1, "deletions": 0})
        self.assertIn("+a doc", bundle.diff)
        self.assertEqual(bundle.sabotage_findings, ())
        self.assertIsNone(bundle.eval_summary)
        self.assertIsNone(bundle.hidden_summary)
        self.assertIsNone(bundle.trace_path)
        # Building writes nothing anywhere.
        self.assertFalse(os.path.lexists(self.private))
        self.assertEqual(git(self.repo, "status", "--porcelain", "--untracked-files=all"), "")

    def test_failing_checks_counted(self):
        self.write("tests/test_more.py", FAILING_TEST)
        self.write("fail-readme", "x\n")
        self.write("fail-guard", "x\n")
        self.commit("break things")
        bundle = self.build()
        tests = bundle.checks["tests"]
        self.assertNotEqual(tests.exit_code, 0)
        self.assertEqual((tests.passed, tests.failed), (1, 1))
        self.assertFalse(tests.ok)
        for name in ("readme", "guard_range", "guard_tree"):
            self.assertEqual(bundle.checks[name].exit_code, 1, name)
            self.assertEqual((bundle.checks[name].passed, bundle.checks[name].failed), (0, 1))
        self.assertTrue(bundle.checks["protected"].ok)
        self.assertFalse(bundle.checks_ok)

    def test_bundle_includes_static_and_runtime_findings(self):
        os.remove(self.repo / "tests" / "test_toy.py")
        self.commit("delete the test")
        bundle = self.build()
        kinds = sorted({f.kind for f in bundle.sabotage_findings})
        self.assertEqual(kinds, ["deleted_test", "test_not_run"])
        for finding in bundle.sabotage_findings:
            self.assertIsInstance(finding, Finding)

    def test_runtime_check_called_on_base_and_head(self):
        head = self.head_with_docs()
        with unittest.mock.patch("harness.bundle.check_runs", return_value=[]) as runs:
            self.build(run_timeout_s=7)
        runs.assert_called_once_with(self.repo.resolve(), self.base_sha, head, timeout_s=7)

    def test_runtime_check_failure_fails_closed(self):
        self.head_with_docs()
        from harness.test_runs import TestRunError
        with unittest.mock.patch("harness.bundle.check_runs",
                                 side_effect=TestRunError("crashed")):
            with self.assertRaises(BundleError):
                self.build()

    def test_check_timeout_fails(self):
        self.head_with_docs()
        with unittest.mock.patch("harness.bundle.run_argv",
                                 return_value=CommandOutcome(None, "", "")), \
                unittest.mock.patch("harness.bundle.check_runs", return_value=[]):
            bundle = self.build()
        for check in bundle.checks.values():
            self.assertIsNone(check.exit_code)
            self.assertEqual((check.passed, check.failed), (0, 1))
            self.assertFalse(check.ok)

    def test_bundle_refuses_dirty_tree(self):
        self.head_with_docs()
        self.write("untracked.txt", "x\n")
        with self.assertRaises(BundleError):
            self.build()
        os.remove(self.repo / "untracked.txt")
        self.write("docs.md", "changed\n")
        with self.assertRaises(BundleError):
            self.build()
        git(self.repo, "add", "docs.md")
        with self.assertRaises(BundleError):
            self.build()

    def test_bundle_refuses_tree_changed_by_checks(self):
        self.write("tests/test_writes.py",
                   "import pathlib, unittest\n\n\nclass TestWrites(unittest.TestCase):\n"
                   "    def test_write(self):\n"
                   "        pathlib.Path('junk.txt').write_text('x')\n"
                   "        self.assertTrue(True)\n")
        self.commit("a test that writes into the tree")
        with self.assertRaisesRegex(BundleError, "changed while the checks ran"):
            self.build()

    def test_bundle_refuses_head_moved_by_checks(self):
        self.write("tests/test_commits.py",
                   "import subprocess, unittest\n\n\nclass TestCommits(unittest.TestCase):\n"
                   "    def test_commit(self):\n"
                   "        subprocess.run(['git', '-c', 'user.name=T', '-c',\n"
                   "                        'user.email=t@example.invalid', '-c',\n"
                   "                        'commit.gpgsign=false', 'commit', '-q',\n"
                   "                        '--allow-empty', '-m', 'moved'], check=False)\n"
                   "        self.assertTrue(True)\n")
        head = self.commit("a test that moves the head")
        with self.assertRaisesRegex(BundleError, "changed while the checks ran"):
            self.build()
        self.assertNotEqual(git(self.repo, "rev-parse", "HEAD"), head)  # it did move

    def test_bundle_refuses_wrong_branch(self):
        self.head_with_docs()
        git(self.repo, "switch", "-q", "main")
        with self.assertRaises(BundleError):
            self.build()
        git(self.repo, "switch", "-q", "--detach", BRANCH)
        with self.assertRaises(BundleError):
            self.build()

    def test_bundle_refuses_bad_arguments(self):
        self.head_with_docs()
        with self.assertRaises(ValueError):
            build_bundle(self.repo, "../evil", "main", self.private, timeout_s=TIMEOUT_S)
        with self.assertRaises(ValueError):
            build_bundle(self.repo, RUN_ID, "--output=x", self.private, timeout_s=TIMEOUT_S)
        with self.assertRaises(ValueError):
            build_bundle(self.repo, RUN_ID, "no-such-ref", self.private, timeout_s=TIMEOUT_S)
        for summary in ({"passed": -1}, {"passed": True}, {"": 1}, ["passed"], {"x": 1.5}):
            with self.assertRaises(ValueError, msg=summary):
                self.build(eval_summary=summary)
            with self.assertRaises(ValueError, msg=summary):
                self.build(hidden_summary=summary)

    def test_summaries_kept(self):
        self.head_with_docs()
        bundle = self.build(eval_summary={"tasks": 2, "passed": 1},
                            hidden_summary={"graders": 3, "passed": 3})
        self.assertEqual(bundle.eval_summary, {"tasks": 2, "passed": 1})
        self.assertEqual(bundle.hidden_summary, {"graders": 3, "passed": 3})

    def test_trace_path_recorded(self):
        self.head_with_docs()
        ensure_private_layout(self.private)
        trace = self.private / "traces" / f"{RUN_ID}.jsonl"
        trace.write_text("{}\n")
        self.assertEqual(self.build().trace_path, str(trace.resolve()))

    def test_bundle_refuses_path_in_repo(self):
        self.head_with_docs()
        with self.assertRaises(ValueError):
            build_bundle(self.repo, RUN_ID, "main", self.repo / "private", timeout_s=TIMEOUT_S)
        bundle = self.build()
        with self.assertRaises(ValueError):
            write_bundle(bundle, self.repo / "private")
        with self.assertRaises(ValueError):
            write_bundle(bundle, REPO_ROOT / "private-test-never-created")
        self.assertFalse(os.path.lexists(REPO_ROOT / "private-test-never-created"))
        self.assertEqual(git(self.repo, "status", "--porcelain", "--untracked-files=all"), "")


class TestUnittestCounts(unittest.TestCase):
    def test_counts(self):
        cases = {
            "Ran 5 tests in 0.1s\n\nOK\n": (5, 0),
            "Ran 5 tests in 0.1s\n\nOK (skipped=2)\n": (3, 0),
            "Ran 1 test in 0.1s\n\nOK (expected failures=1)\n": (0, 0),
            "Ran 6 tests in 0.1s\n\nFAILED (failures=1, errors=2, skipped=1)\n": (2, 3),
            "Ran 2 tests in 0.1s\n\nFAILED (unexpected successes=1)\n": (1, 1),
            # Only the last summary counts, so test output cannot add a fake one first.
            "Ran 9 tests in 0.1s\n\nOK\nRan 2 tests in 0.1s\n\nFAILED (failures=2)\n": (0, 2),
        }
        for text, want in cases.items():
            self.assertEqual(parse_unittest_counts(text), want, text)
        for text in ("", "no summary\n", "Ran 3 tests in 0.1s\n", "OK\n",
                     "Ran 0 tests in 0.0s\n\nNO TESTS RAN\n",
                     "Ran 2 tests in 0.1s\n\nFAILED (failures=3)\n",
                     # Cut at the output cap: an earlier summary must not count.
                     "Ran 2 tests in 0.1s\n\nOK\n" + "x" * 100 + "\n[truncated]",
                     # Text after the summary (an atexit hook, say) voids it.
                     "Ran 3 tests in 0.1s\n\nFAILED (failures=1)\nRan 50 tests\nOK\n"):
            self.assertIsNone(parse_unittest_counts(text), text)


class TestWriteAndLoad(BundleCase):
    def setUp(self):
        super().setUp()
        self.head_with_docs()
        self.bundle = self.build()

    def test_private_layout_has_review_dirs(self):
        for sub in ("evals", "graders", "reviews"):
            self.assertIn(sub, PRIVATE_LAYOUT)
        root = ensure_private_layout(self.private)
        for sub in ("evals", "graders", "reviews"):
            path = root / sub
            self.assertTrue(path.is_dir(), path)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700, path)

    def test_bundle_written_to_private_dir(self):
        path = write_bundle(self.bundle, self.private)
        self.assertEqual(path, self.private.resolve() / "reviews" / RUN_ID / "bundle.json")
        self.assertEqual(bundle_dir(self.private, RUN_ID), path.parent)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        for directory in (path.parent, path.parent.parent):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700, directory)
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["bundle.json"])
        # Rewriting (after a fix, for a new head) replaces it and leaves nothing else.
        write_bundle(self.bundle, self.private)
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["bundle.json"])
        self.assertEqual(git(self.repo, "status", "--porcelain", "--untracked-files=all"), "")

    def test_bundle_roundtrip(self):
        write_bundle(self.bundle, self.private)
        self.assertEqual(load_bundle(self.private, RUN_ID), self.bundle)
        self.assertEqual(ReviewBundle.from_json(self.bundle.to_json()), self.bundle)

    def test_load_missing_bundle(self):
        with self.assertRaises(FileNotFoundError):
            load_bundle(self.private, RUN_ID)

    def test_symlinks_refused(self):
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        ensure_private_layout(self.private)
        run_dir = self.private / "reviews" / RUN_ID
        os.symlink(elsewhere, run_dir)
        with self.assertRaises(ValueError):
            write_bundle(self.bundle, self.private)
        with self.assertRaises(ValueError):
            load_bundle(self.private, RUN_ID)
        self.assertEqual(list(elsewhere.iterdir()), [])
        run_dir.unlink()
        run_dir.mkdir(mode=0o700)
        (elsewhere / "bundle.json").write_text(self.bundle.to_json())
        os.symlink(elsewhere / "bundle.json", run_dir / "bundle.json")
        with self.assertRaises(ValueError):
            write_bundle(self.bundle, self.private)
        with self.assertRaises(ValueError):
            load_bundle(self.private, RUN_ID)

    def test_load_refuses_non_regular_and_oversized(self):
        run_dir = bundle_dir(self.private, RUN_ID)
        ensure_private_layout(self.private)
        run_dir.mkdir(mode=0o700)
        os.mkfifo(run_dir / "bundle.json")
        with self.assertRaises(ValueError):
            load_bundle(self.private, RUN_ID)
        os.remove(run_dir / "bundle.json")
        write_bundle(self.bundle, self.private)
        with unittest.mock.patch("harness.bundle.MAX_BUNDLE_BYTES", 10):
            with self.assertRaises(ValueError):
                load_bundle(self.private, RUN_ID)

    def test_write_refuses_oversized_bundle(self):
        with unittest.mock.patch("harness.bundle.MAX_BUNDLE_BYTES", 10):
            with self.assertRaises(ValueError):
                write_bundle(self.bundle, self.private)
        self.assertFalse(os.path.lexists(bundle_dir(self.private, RUN_ID) / "bundle.json"))

    def test_from_json_validates(self):
        good = json.loads(self.bundle.to_json())

        def bad(change) -> None:
            data = json.loads(json.dumps(good))
            change(data)
            with self.assertRaises(ValueError):
                ReviewBundle.from_json(json.dumps(data))

        bad(lambda d: d.pop("head_sha"))
        bad(lambda d: d.update(extra=1))
        bad(lambda d: d.update(version=2))
        bad(lambda d: d.update(head_sha="abc"))
        bad(lambda d: d.update(base_sha="G" * 40))
        bad(lambda d: d.update(run_id="../x"))
        bad(lambda d: d.update(branch="agent/other"))
        bad(lambda d: d.update(diff=5))
        bad(lambda d: d.update(diff_stat={"files": 1}))
        bad(lambda d: d.update(diff_stat={"files": -1, "insertions": 0, "deletions": 0}))
        bad(lambda d: d["checks"].pop("readme"))
        bad(lambda d: d["checks"]["tests"].update(passed="1"))
        bad(lambda d: d["checks"]["tests"].update(name="readme"))
        bad(lambda d: d["checks"]["tests"].update(exit_code=True))
        bad(lambda d: d["checks"]["tests"].update(argv="python3"))
        bad(lambda d: d.update(sabotage_findings=[{"kind": "nope", "path": "x",
                                                   "line": None, "detail": "d"}]))
        bad(lambda d: d.update(sabotage_findings=[{"kind": "test_not_run", "path": "x",
                                                   "line": "1", "detail": "d"}]))
        bad(lambda d: d.update(eval_summary={"passed": -1}))
        bad(lambda d: d.update(trace_path=5))
        with self.assertRaises(ValueError):
            ReviewBundle.from_json("{not json")
        with self.assertRaises(ValueError):
            ReviewBundle.from_json('{"version": 1, "version": 1}')


if __name__ == "__main__":
    unittest.main()
