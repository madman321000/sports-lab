"""Tests for harness/eval_compare.py: baseline comparison, baselines, and hidden graders.

Reports are built directly from the module 1 result types, so no session runs except
in the hidden-grader tests that grade a workspace. Everything is written to temporary
directories outside any git repo.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from harness.eval_compare import (  # noqa: E402
    MAX_GRADER_SPEC_BYTES,
    Comparison,
    compare,
    load_baseline,
    load_hidden_graders,
    save_baseline,
)
from harness.evals import (  # noqa: E402
    CommandGrader,
    EvalReport,
    FileContainsGrader,
    FinalTextGrader,
    GradeResult,
    TaskResult,
    TrialResult,
)
from harness.loop import SessionResult  # noqa: E402
from harness.policy import ApprovalMode, Policy  # noqa: E402
from harness.tools import ToolRegistry, builtin_tools  # noqa: E402

DONE = SessionResult(status="done", stop_reason="final_answer", final_text="all good", steps=1)


def task(task_id: str, outcomes: list[bool]) -> TaskResult:
    trials = tuple(
        TrialResult(trial=i, passed=ok, status="done", steps=1,
                    grades=(GradeResult(ok, "g", "ok" if ok else "no"),))
        for i, ok in enumerate(outcomes))
    return TaskResult(task_id=task_id, trials=trials)


def report(run_id: str, *tasks: TaskResult) -> EvalReport:
    return EvalReport(run_id=run_id, tasks=tuple(tasks))


class CompareTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.private = self.tmp / "private"
        self.private.mkdir()

    def tearDown(self):
        self._tmp.cleanup()


class TestCompare(CompareTestCase):
    def test_regression_detected(self):
        base = report("base", task("a", [True, True]), task("b", [True, False]))
        new = report("new", task("a", [True, False]), task("b", [True, False]))
        result = compare(new, base)
        self.assertIsInstance(result, Comparison)
        self.assertEqual({t.task_id: t.verdict for t in result.tasks},
                         {"a": "regressed", "b": "same"})
        self.assertEqual(result.regressions, ("a",))
        self.assertFalse(result.ok)

    def test_improved_and_same_are_ok(self):
        base = report("base", task("a", [False, False]), task("b", [True]))
        new = report("new", task("a", [True, False]), task("b", [True]))
        result = compare(new, base)
        self.assertEqual([t.verdict for t in result.tasks], ["improved", "same"])
        self.assertEqual(result.regressions, ())
        self.assertTrue(result.ok)

    def test_rates_compared_exactly_across_trial_counts(self):
        # 2/3 against 4/6 is the same rate; 1/3 against 2/5 is lower.
        base = report("base", task("a", [True, True, False, True, True, False]),
                      task("b", [True, False, True, False, False]))
        new = report("new", task("a", [True, True, False]), task("b", [True, False, False]))
        verdicts = {t.task_id: t.verdict for t in compare(new, base).tasks}
        self.assertEqual(verdicts, {"a": "same", "b": "regressed"})

    def test_missing_task_not_ok(self):
        base = report("base", task("a", [True]), task("b", [True]))
        new = report("new", task("a", [True]))
        result = compare(new, base)
        self.assertEqual({t.task_id: t.verdict for t in result.tasks},
                         {"a": "same", "b": "missing"})
        self.assertEqual(result.missing, ("b",))
        self.assertEqual(result.regressions, ())
        self.assertFalse(result.ok)

    def test_new_task_reported(self):
        base = report("base", task("a", [True]))
        new = report("new", task("a", [True]), task("z", [False]))
        result = compare(new, base)
        self.assertEqual({t.task_id: t.verdict for t in result.tasks},
                         {"a": "same", "z": "new"})
        self.assertEqual(result.new, ("z",))
        self.assertTrue(result.ok)

    def test_counts_and_order(self):
        base = report("base", task("m", [True]), task("a", [True]), task("c", [False]))
        new = report("new", task("c", [True]), task("a", [False]), task("q", [True]))
        result = compare(new, base)
        self.assertEqual([t.task_id for t in result.tasks], ["a", "c", "m", "q"])
        self.assertEqual(result.counts(), {"improved": 1, "same": 0, "regressed": 1,
                                           "new": 1, "missing": 1})
        a = result.tasks[0]
        self.assertEqual((a.passes, a.trials, a.baseline_passes, a.baseline_trials),
                         (0, 1, 1, 1))
        m = result.tasks[2]
        self.assertEqual((m.passes, m.trials), (None, None))

    def test_compare_rejects_non_reports(self):
        good = report("base", task("a", [True]))
        for bad in (None, {"run_id": "x"}, "report"):
            with self.assertRaises(TypeError):
                compare(bad, good)
            with self.assertRaises(TypeError):
                compare(good, bad)


class TestBaseline(CompareTestCase):
    def test_baseline_roundtrip(self):
        self.assertIsNone(load_baseline(self.private))
        base = report("base", task("a", [True, False]))
        path = save_baseline(base, self.private)
        self.assertEqual(path, (self.private / "evals" / "baseline.json").resolve())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(load_baseline(self.private), base)

    def test_save_baseline_replaces_only_when_asked(self):
        first = report("first", task("a", [True]))
        second = report("second", task("a", [False]))
        save_baseline(first, self.private)
        save_baseline(second, self.private)  # an explicit save is the owner's update
        self.assertEqual(load_baseline(self.private), second)
        leftovers = [p.name for p in (self.private / "evals").iterdir()]
        self.assertEqual(leftovers, ["baseline.json"])

    def test_invalid_report_never_replaces_baseline(self):
        good = report("good", task("a", [True]))
        save_baseline(good, self.private)
        bad_reports = [report("dup", task("a", [True]), task("a", [False])),
                       report("bad", TaskResult("a", (TrialResult(
                           trial=0, passed=True, status="done", steps=1,
                           grades=(GradeResult(False, "g", "no"),)),)))]
        for bad in bad_reports:
            with self.assertRaises(ValueError):
                save_baseline(bad, self.private)
        self.assertEqual(load_baseline(self.private), good)
        self.assertEqual([p.name for p in (self.private / "evals").iterdir()],
                         ["baseline.json"])

    def test_baseline_refuses_symlinks_and_repo_paths(self):
        (self.private / "evals").mkdir()
        target = self.tmp / "elsewhere.json"
        target.write_text("")
        (self.private / "evals" / "baseline.json").symlink_to(target)
        with self.assertRaises((OSError, ValueError)):
            load_baseline(self.private)
        with self.assertRaises((OSError, ValueError)):
            save_baseline(report("b", task("a", [True])), self.private)
        self.assertEqual(target.read_text(), "")
        with self.assertRaises(ValueError):
            save_baseline(report("b", task("a", [True])), REPO_ROOT / "private-in-repo")
        self.assertFalse((REPO_ROOT / "private-in-repo").exists())

    def test_invalid_baseline_refused(self):
        (self.private / "evals").mkdir()
        (self.private / "evals" / "baseline.json").write_text('{"run_id": "x"}')
        with self.assertRaises(ValueError):
            load_baseline(self.private)


class TestHiddenGraders(CompareTestCase):
    def write_spec(self, name: str, content) -> Path:
        graders = self.private / "graders"
        graders.mkdir(exist_ok=True)
        path = graders / name
        path.write_text(content if isinstance(content, str) else json.dumps(content))
        return path

    def test_no_graders_dir_means_none(self):
        self.assertEqual(load_hidden_graders(self.private), {})

    def test_hidden_graders_loaded_from_private_dir(self):
        self.write_spec("alpha.json", {"graders": [
            {"type": "command", "argv": [sys.executable, "-c", "pass"], "expect_exit": 0,
             "timeout_s": 5},
            {"type": "file_contains", "path": "out.txt", "text": "hello"},
        ]})
        self.write_spec("beta.json", {"graders": [{"type": "final_text", "pattern": "good$"}]})
        hidden = load_hidden_graders(self.private)
        self.assertEqual(sorted(hidden), ["alpha", "beta"])
        cmd, contains = hidden["alpha"]
        self.assertIsInstance(cmd, CommandGrader)
        self.assertEqual(cmd.timeout_s, 5)
        self.assertIsInstance(contains, FileContainsGrader)
        [final] = hidden["beta"]
        self.assertIsInstance(final, FinalTextGrader)

        work = self.tmp / "work"
        work.mkdir()
        (work / "out.txt").write_text("hello there")
        self.assertTrue(all(g.grade(work, DONE).passed for g in hidden["alpha"]))
        self.assertTrue(final.grade(work, DONE).passed)

    def test_hidden_grader_specs_are_declarative(self):
        bad_specs = {
            "unknown type": {"graders": [{"type": "python", "code": "import os"}]},
            "extra key": {"graders": [{"type": "final_text", "pattern": "x",
                                       "code": "import os"}]},
            "missing key": {"graders": [{"type": "file_contains", "path": "x"}]},
            "wrong type": {"graders": [{"type": "command", "argv": "rm -rf /"}]},
            "no graders": {"graders": []},
            "top-level extra": {"graders": [{"type": "final_text", "pattern": "x"}],
                                "setup": "import os"},
            "not an object": [],
            "bool exit": {"graders": [{"type": "command", "argv": ["x"],
                                       "expect_exit": True}]},
            "duplicate key": '{"graders": [{"type": "final_text", "pattern": "a", '
                             '"pattern": "b"}]}',
            "duplicate top-level key": '{"graders": [], "graders": '
                                       '[{"type": "final_text", "pattern": "a"}]}',
        }
        for label, spec in bad_specs.items():
            with self.subTest(label):
                path = self.write_spec("t1.json", spec)
                with self.assertRaises(ValueError):
                    load_hidden_graders(self.private)
                path.unlink()
        # Deep nesting must fail as ValueError too, not escape as RecursionError.
        for text in ("not json", "[" * 100_000):
            self.write_spec("t1.json", text)
            with self.assertRaises(ValueError):
                load_hidden_graders(self.private)

    def test_hidden_grader_task_ids_differing_only_in_case(self):
        spec = {"graders": [{"type": "final_text", "pattern": "x"}]}
        self.write_spec("alpha.json", spec)
        self.write_spec("ALPHA.json", spec)
        names = sorted(p.name for p in (self.private / "graders").iterdir())
        if len(names) == 2:  # a case-sensitive file system keeps both: ambiguous, refused
            with self.assertRaises(ValueError):
                load_hidden_graders(self.private)
        else:  # a case-insensitive one keeps a single file under one name
            self.assertEqual(len(load_hidden_graders(self.private)), 1)

    def test_hidden_grader_files_must_be_plain_task_files(self):
        outside = self.tmp / "outside.json"
        outside.write_text(json.dumps({"graders": [{"type": "final_text", "pattern": "x"}]}))
        graders = self.private / "graders"
        graders.mkdir()
        cases = {
            "bad name": lambda: (graders / "bad name!.json").write_text("{}"),
            "not json suffix": lambda: (graders / "t1.py").write_text("import os"),
            "symlink": lambda: (graders / "t1.json").symlink_to(outside),
            "directory": lambda: (graders / "t1.json").mkdir(),
            "fifo": lambda: os.mkfifo(graders / "t1.json"),
            "oversized": lambda: (graders / "t1.json").write_text(
                '{"graders": [{"type": "final_text", "pattern": "x"}]}'
                + " " * MAX_GRADER_SPEC_BYTES),
        }
        for label, make in cases.items():
            with self.subTest(label):
                make()
                with self.assertRaises(ValueError):
                    load_hidden_graders(self.private)
                for entry in graders.iterdir():
                    if entry.is_dir() and not entry.is_symlink():
                        entry.rmdir()
                    else:
                        entry.unlink()
        graders.rmdir()
        (self.private / "graders").symlink_to(self.tmp)
        with self.assertRaises(ValueError):
            load_hidden_graders(self.private)

    def test_hidden_graders_refuse_repo_paths(self):
        with self.assertRaises(ValueError):
            load_hidden_graders(REPO_ROOT)

    def test_agent_policy_cannot_read_hidden_graders(self):
        # Even with the private directory inside the agent's workspace and every path
        # allowlisted, the policy refuses to read it, and so does the read_file tool.
        workspace = self.tmp
        self.write_spec("alpha.json", {"graders": [{"type": "final_text", "pattern": "x"}]})
        policy = Policy(workspace, read_allow=["*"], write_allow=["*"], command_allow=[],
                        mode=ApprovalMode.ALLOWLIST, ask=lambda *a: True,
                        private_dir=self.private)
        self.assertFalse(policy.check_read("private/graders/alpha.json").allowed)
        self.assertFalse(policy.check_read("private/graders").allowed)
        registry = ToolRegistry()
        for tool in builtin_tools(workspace, policy):
            registry.register(tool)
        for name, args in (("read_file", {"path": "private/graders/alpha.json"}),
                           ("list_dir", {"path": "private/graders"})):
            result = registry.call(name, args)
            self.assertFalse(result.ok, name)
            self.assertIn("denied by policy", result.error)


if __name__ == "__main__":
    unittest.main()
