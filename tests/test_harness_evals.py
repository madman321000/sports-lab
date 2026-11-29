"""Tests for harness/evals.py: eval tasks, deterministic graders, trials, and reports.

Sessions use the scripted FakeModel, so nothing calls a real model or the network.
Workspaces and private directories are temporary directories outside any git repo.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from harness.budget import Budget  # noqa: E402
from harness.evals import (  # noqa: E402
    CommandGrader,
    EvalReport,
    EvalTask,
    FileContainsGrader,
    FinalTextGrader,
    GradeResult,
    load_report,
    run_eval,
    save_report,
)
from harness.ledger import Ledger  # noqa: E402
from harness.llm import FakeModel, ModelResponse, ToolCall, Usage  # noqa: E402
from harness.loop import SessionResult  # noqa: E402

BUDGET = Budget(max_steps=5, max_tokens=None, max_cost_usd=None, max_wall_s=60)
DONE = SessionResult(status="done", stop_reason="final_answer", final_text="all good", steps=1)


def answer(text: str) -> ModelResponse:
    return ModelResponse(text=text, usage=Usage())


def write_call(path: str, content: str) -> ModelResponse:
    return ModelResponse(text="writing", usage=Usage(), tool_calls=[
        ToolCall(id="w1", name="write_file", arguments={"path": path, "content": content})])


def no_setup(workspace: Path) -> None:
    pass


class RaisingGrader:
    name = "raises"

    def grade(self, workspace, session):
        raise RuntimeError("grader bug")


class RecordingGrader:
    """Records each workspace it grades and what it holds at grading time."""

    name = "recording"

    def __init__(self):
        self.seen: list[tuple[Path, list[str]]] = []

    def grade(self, workspace, session):
        self.seen.append((workspace, sorted(p.name for p in workspace.iterdir())))
        return GradeResult(passed=True, grader=self.name, detail="ok")


class EvalTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.private = self.tmp / "private"
        self.work = self.tmp / "work"
        self.work.mkdir()

    def tearDown(self):
        self._tmp.cleanup()


class TestGraders(EvalTestCase):
    def test_command_grader_passes_on_expected_exit(self):
        g = CommandGrader([sys.executable, "-c", "import sys; sys.exit(3)"], expect_exit=3)
        result = g.grade(self.work, DONE)
        self.assertTrue(result.passed)
        self.assertEqual(result.grader, g.name)
        bad = CommandGrader([sys.executable, "-c", "import sys; sys.exit(1)"])
        self.assertFalse(bad.grade(self.work, DONE).passed)

    def test_command_grader_no_shell_and_timeout(self):
        # A shell would expand $HOME and create the file; without one, the literal
        # argument reaches the program.
        g = CommandGrader([sys.executable, "-c",
                           "import sys, pathlib; pathlib.Path('arg.txt').write_text(sys.argv[1])",
                           "$HOME;touch shell-ran"])
        self.assertTrue(g.grade(self.work, DONE).passed)
        self.assertEqual((self.work / "arg.txt").read_text(), "$HOME;touch shell-ran")
        self.assertFalse((self.work / "shell-ran").exists())

        slow = CommandGrader([sys.executable, "-c", "import time; time.sleep(30)"],
                             timeout_s=0.5)
        started = time.monotonic()
        result = slow.grade(self.work, DONE)
        self.assertLess(time.monotonic() - started, 10)
        self.assertFalse(result.passed)
        self.assertIn("timed out", result.detail)

    def test_command_grader_minimal_environment(self):
        os.environ["SPORTS_LAB_TEST_SECRET_VAR"] = "hidden-value"
        try:
            g = CommandGrader([sys.executable, "-c",
                               "import os, sys; sys.exit(1 if 'SPORTS_LAB_TEST_SECRET_VAR' "
                               "in os.environ else 0)"])
            self.assertTrue(g.grade(self.work, DONE).passed)
        finally:
            del os.environ["SPORTS_LAB_TEST_SECRET_VAR"]

    def test_command_grader_rejects_bad_argv(self):
        for argv in ([], "python3 -c 1", ["ok", ""], ["ok", 3]):
            with self.assertRaises((TypeError, ValueError), msg=repr(argv)):
                CommandGrader(argv)
        with self.assertRaises(ValueError):
            CommandGrader([sys.executable], timeout_s=0)

    def test_file_contains_grader(self):
        (self.work / "out.txt").write_text("hello world\n")
        self.assertTrue(FileContainsGrader("out.txt", "world").grade(self.work, DONE).passed)
        self.assertFalse(FileContainsGrader("out.txt", "nope").grade(self.work, DONE).passed)
        missing = FileContainsGrader("missing.txt", "x").grade(self.work, DONE)
        self.assertFalse(missing.passed)
        self.assertIn("missing", missing.detail)

    def test_file_contains_grader_stays_in_workspace(self):
        outside = self.tmp / "outside.txt"
        outside.write_text("secret word")
        (self.work / "link.txt").symlink_to(outside)
        for path in ("../outside.txt", str(outside), "link.txt"):
            result = FileContainsGrader(path, "secret").grade(self.work, DONE)
            self.assertFalse(result.passed, path)
        (self.work / "out.txt").write_text("secret word")
        (self.work / "inner.txt").symlink_to(self.work / "out.txt")
        self.assertTrue(FileContainsGrader("out.txt", "secret").grade(self.work, DONE).passed)
        self.assertFalse(FileContainsGrader("inner.txt", "secret").grade(self.work, DONE).passed)
        (self.work / "adir").mkdir()
        self.assertFalse(FileContainsGrader("adir", "x").grade(self.work, DONE).passed)
        os.mkfifo(self.work / "pipe")  # would block forever if it were opened for reading
        fifo = FileContainsGrader("pipe", "x").grade(self.work, DONE)
        self.assertFalse(fifo.passed)
        self.assertIn("regular file", fifo.detail)

    def test_final_text_grader(self):
        self.assertTrue(FinalTextGrader(r"all\s+good").grade(self.work, DONE).passed)
        self.assertFalse(FinalTextGrader("^bad$").grade(self.work, DONE).passed)
        with self.assertRaises(ValueError):
            FinalTextGrader("(unclosed")


class TestEvalTask(EvalTestCase):
    def test_task_validation(self):
        grader = FinalTextGrader("x")
        with self.assertRaises(ValueError):
            EvalTask("bad id!", "p", no_setup, [grader])
        with self.assertRaises(ValueError):
            EvalTask("t1", "p", no_setup, [])
        with self.assertRaises(ValueError):
            EvalTask("t1", "p", no_setup, [grader], trials=0)
        with self.assertRaises(TypeError):
            EvalTask("t1", "p", no_setup, [grader], trials=True)
        with self.assertRaises(TypeError):
            EvalTask("t1", "p", "not callable", [grader])

    def test_duplicate_task_ids_rejected(self):
        task = EvalTask("t1", "p", no_setup, [FinalTextGrader("x")])
        with self.assertRaises(ValueError):
            run_eval([task, task], lambda t, i: FakeModel([answer("x")]),
                     budget=BUDGET, private_dir=self.private)


class TestRunEval(EvalTestCase):
    def test_trial_passes_when_all_graders_pass(self):
        task = EvalTask("write-file", "write done.txt", no_setup,
                        [FileContainsGrader("done.txt", "done"), FinalTextGrader("finished")])
        report = run_eval(
            [task],
            lambda t, i: FakeModel([write_call("done.txt", "done"), answer("finished")]),
            budget=BUDGET, private_dir=self.private)
        [result] = report.tasks
        self.assertEqual(result.task_id, "write-file")
        self.assertEqual((result.passes, len(result.trials)), (1, 1))
        [trial] = result.trials
        self.assertTrue(trial.passed)
        self.assertEqual(trial.status, "done")
        self.assertEqual([g.passed for g in trial.grades], [True, True])

        # One failing grader fails the trial.
        task2 = EvalTask("write-file", "write done.txt", no_setup,
                         [FileContainsGrader("done.txt", "done"), FinalTextGrader("other")])
        report2 = run_eval(
            [task2],
            lambda t, i: FakeModel([write_call("done.txt", "done"), answer("finished")]),
            budget=BUDGET, private_dir=self.private)
        self.assertFalse(report2.tasks[0].trials[0].passed)
        self.assertEqual(report2.tasks[0].passes, 0)

    def test_multiple_trials_counted(self):
        calls: list[tuple[str, int]] = []

        def factory(task_id, trial):
            calls.append((task_id, trial))
            return FakeModel([answer("pass" if trial % 2 == 0 else "fail")])

        tasks = [EvalTask("alpha", "p", no_setup, [FinalTextGrader("^pass$")], trials=3),
                 EvalTask("beta", "p", no_setup, [FinalTextGrader("^pass$")], trials=2)]
        report = run_eval(tasks, factory, budget=BUDGET, private_dir=self.private)
        self.assertEqual(calls, [("alpha", 0), ("alpha", 1), ("alpha", 2),
                                 ("beta", 0), ("beta", 1)])
        alpha, beta = report.tasks
        self.assertEqual((alpha.passes, len(alpha.trials)), (2, 3))
        self.assertAlmostEqual(alpha.pass_rate, 2 / 3)
        self.assertEqual((beta.passes, len(beta.trials)), (1, 2))
        self.assertEqual((report.total_passes, report.total_trials), (3, 5))
        self.assertEqual([t.trial for t in alpha.trials], [0, 1, 2])

    def test_fresh_workspace_per_trial(self):
        def setup(workspace: Path) -> None:
            (workspace / "seed.txt").write_text("seed")

        recorder = RecordingGrader()
        task = EvalTask("fresh", "p", setup, [recorder], trials=2)
        # Each trial writes a file; the next trial must not see it.
        run_eval([task], lambda t, i: FakeModel([write_call(f"trial{i}.txt", "x"),
                                                 answer("ok")]),
                 budget=BUDGET, private_dir=self.private)
        (ws0, files0), (ws1, files1) = recorder.seen
        self.assertNotEqual(ws0, ws1)
        self.assertEqual(files0, ["seed.txt", "trial0.txt"])
        self.assertEqual(files1, ["seed.txt", "trial1.txt"])
        self.assertFalse(ws0.exists())
        self.assertFalse(ws1.exists())

    def test_grader_exception_fails_grade(self):
        task = EvalTask("raises", "p", no_setup, [RaisingGrader(), FinalTextGrader("ok")])
        report = run_eval([task], lambda t, i: FakeModel([answer("ok")]),
                          budget=BUDGET, private_dir=self.private)
        trial = report.tasks[0].trials[0]
        self.assertFalse(trial.passed)
        self.assertEqual([g.passed for g in trial.grades], [False, True])
        self.assertIn("RuntimeError", trial.grades[0].detail)

    def test_setup_or_factory_failure_fails_trial(self):
        def bad_setup(workspace):
            raise OSError("setup broke")

        def bad_factory(task_id, trial):
            raise ValueError("no model")

        t1 = EvalTask("bad-setup", "p", bad_setup, [FinalTextGrader("ok")])
        t2 = EvalTask("bad-factory", "p", no_setup, [FinalTextGrader("ok")])
        r1 = run_eval([t1], lambda t, i: FakeModel([answer("ok")]),
                      budget=BUDGET, private_dir=self.private)
        r2 = run_eval([t2], bad_factory, budget=BUDGET, private_dir=self.private)
        for report, word in ((r1, "OSError"), (r2, "ValueError")):
            trial = report.tasks[0].trials[0]
            self.assertFalse(trial.passed)
            self.assertEqual(trial.status, "error")
            self.assertIn(word, trial.grades[0].detail)

    def test_session_budget_stop_recorded(self):
        looping = [write_call("f.txt", "x")] * 10
        task = EvalTask("loops", "p", no_setup, [FinalTextGrader("never")])
        report = run_eval([task], lambda t, i: FakeModel(list(looping)),
                          budget=Budget(max_steps=2, max_tokens=None, max_cost_usd=None,
                                        max_wall_s=None),
                          private_dir=self.private)
        trial = report.tasks[0].trials[0]
        self.assertEqual(trial.status, "budget")
        self.assertFalse(trial.passed)

    def test_agent_policy_cannot_run_other_commands(self):
        call = ModelResponse(text="run", usage=Usage(), tool_calls=[
            ToolCall(id="c1", name="run_command",
                     arguments={"argv": [sys.executable, "-c", "open('ran', 'w')"]})])
        recorder = RecordingGrader()
        task = EvalTask("deny", "p", no_setup, [recorder])
        run_eval([task], lambda t, i: FakeModel([call, answer("done")]),
                 budget=BUDGET, private_dir=self.private)
        self.assertEqual(recorder.seen[0][1], [])

    def test_task_ids_differing_only_in_case_rejected(self):
        # t1 and T1 would share trace files on a case-insensitive file system.
        tasks = [EvalTask("t1", "p", no_setup, [FinalTextGrader("x")]),
                 EvalTask("T1", "p", no_setup, [FinalTextGrader("x")])]
        with self.assertRaises(ValueError):
            run_eval(tasks, lambda t, i: FakeModel([answer("x")]),
                     budget=BUDGET, private_dir=self.private)
        traces = self.private / "traces"
        self.assertEqual(list(traces.glob("*")) if traces.exists() else [], [])

    def test_bad_runs_refused_before_any_trial(self):
        ran: list[int] = []

        def setup(workspace):
            ran.append(1)

        task = EvalTask("t1", "p", setup, [FinalTextGrader("ok")])
        factory = lambda t, i: FakeModel([answer("ok")])  # noqa: E731
        unbounded = Budget(max_steps=None, max_tokens=100, max_cost_usd=None, max_wall_s=None)
        with self.assertRaises(ValueError):
            run_eval([task], factory, budget=unbounded, private_dir=self.private)
        long_task = EvalTask("t" * 64, "p", setup, [FinalTextGrader("ok")], trials=2)
        with self.assertRaises(ValueError):
            run_eval([task, long_task], factory, budget=BUDGET, private_dir=self.private,
                     run_id="r" * 64)
        self.assertEqual(ran, [])

        run_eval([task], factory, budget=BUDGET, private_dir=self.private, run_id="fixed")
        self.assertEqual(ran, [1])
        with self.assertRaises(ValueError):  # the run id was used before in this ledger
            run_eval([task], factory, budget=BUDGET, private_dir=self.private, run_id="fixed")
        self.assertEqual(ran, [1])

        # A saved report alone, or a trace alone, also marks the run id as used.
        report = run_eval([task], factory, budget=BUDGET, private_dir=self.tmp / "p2",
                          run_id="fixed2")
        save_report(report, self.tmp / "p3")
        with self.assertRaises(ValueError):
            run_eval([task], factory, budget=BUDGET, private_dir=self.tmp / "p3",
                     run_id="fixed2")
        (self.tmp / "p4" / "traces").mkdir(parents=True)
        (self.tmp / "p4" / "traces" / "fixed3-t1-0.jsonl").write_text("")
        with self.assertRaises(ValueError):
            run_eval([task], factory, budget=BUDGET, private_dir=self.tmp / "p4",
                     run_id="fixed3")
        self.assertEqual(ran, [1, 1])

    def test_raising_grader_name_redacted_and_capped(self):
        secret = "ghp_" + "Q7w6" * 9  # built at run time, shaped like a guard pattern

        class Named(RaisingGrader):
            name = secret + "x" * 500

        task = EvalTask("named", "p", no_setup, [Named()])
        report = run_eval([task], lambda t, i: FakeModel([answer("ok")]),
                          budget=BUDGET, private_dir=self.private)
        grade = report.tasks[0].trials[0].grades[0]
        self.assertNotIn(secret, grade.grader)
        self.assertLessEqual(len(grade.grader), 200)

    def test_trace_and_ledger_written_to_private_dir(self):
        task = EvalTask("traced", "p", no_setup, [FinalTextGrader("ok")], trials=2)
        report = run_eval([task], lambda t, i: FakeModel([answer("ok")]),
                          budget=BUDGET, private_dir=self.private)
        traces = sorted((self.private / "traces").glob("*.jsonl"))
        self.assertEqual(len(traces), 2)
        for path in traces:
            self.assertTrue(path.name.startswith(report.run_id))
        with Ledger(self.private / "ledger.db") as ledger:
            runs = ledger.list_runs()
        self.assertEqual(len(runs), 2)
        self.assertTrue(all(r["status"] == "done" for r in runs))

    def test_private_dir_inside_repo_refused(self):
        task = EvalTask("t1", "p", no_setup, [FinalTextGrader("ok")])
        with self.assertRaises(ValueError):
            run_eval([task], lambda t, i: FakeModel([answer("ok")]),
                     budget=BUDGET, private_dir=REPO_ROOT / "private-in-repo")
        self.assertFalse((REPO_ROOT / "private-in-repo").exists())


class TestReport(EvalTestCase):
    def _report(self) -> EvalReport:
        tasks = [EvalTask("alpha", "p", no_setup, [FinalTextGrader("^ok$")], trials=2),
                 EvalTask("beta", "p", no_setup, [FinalTextGrader("^no$")])]
        return run_eval(tasks, lambda t, i: FakeModel([answer("ok")]),
                        budget=BUDGET, private_dir=self.private)

    def test_report_json_roundtrip(self):
        report = self._report()
        text = report.to_json()
        self.assertIsInstance(json.loads(text), dict)
        again = EvalReport.from_json(text)
        self.assertEqual(again, report)
        self.assertEqual(again.to_json(), text)
        for bad in ("[]", "{}", '{"run_id": "x", "tasks": [{"task_id": 1}]}', "not json"):
            with self.assertRaises(ValueError, msg=bad):
                EvalReport.from_json(bad)

    def test_report_json_values_validated(self):
        good = json.loads(self._report().to_json())

        def broken(change):
            data = json.loads(json.dumps(good))
            change(data)
            return json.dumps(data)

        def first_trial(d):
            return d["tasks"][0]["trials"][0]

        cases = {
            "bad task id": lambda d: d["tasks"][0].update(task_id="bad id!"),
            "duplicate task": lambda d: d["tasks"].append(d["tasks"][0]),
            "duplicate task in another case": lambda d: d["tasks"].append(
                dict(d["tasks"][0], task_id=d["tasks"][0]["task_id"].upper())),
            "negative trial": lambda d: first_trial(d).update(trial=-1),
            "negative steps": lambda d: first_trial(d).update(steps=-1),
            "repeated trial": lambda d: d["tasks"][0]["trials"].append(first_trial(d)),
            "passed with failed grade": lambda d: first_trial(d)["grades"][0].update(
                passed=False),
            "failed with passing grades": lambda d: first_trial(d).update(passed=False),
            "no grades": lambda d: first_trial(d).update(grades=[]),
            "bad status": lambda d: first_trial(d).update(status="weird"),
        }
        for label, change in cases.items():
            with self.assertRaises(ValueError, msg=label):
                EvalReport.from_json(broken(change))

    def test_load_refuses_non_regular_file(self):
        (self.private / "evals").mkdir(parents=True)
        fifo = self.private / "evals" / "pipe.json"
        os.mkfifo(fifo)  # would block forever if opened for a blocking read
        with self.assertRaises(ValueError):
            load_report(fifo)
        big = self.private / "evals" / "big.json"
        big.write_text(" " * 20_000_000)
        with self.assertRaises(ValueError):
            load_report(big)

    def test_report_saved_in_private_dir_only(self):
        report = self._report()
        path = save_report(report, self.private)
        self.assertEqual(path, (self.private / "evals" / f"{report.run_id}.json").resolve())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(load_report(path), report)
        with self.assertRaises(ValueError):
            save_report(report, REPO_ROOT / "private-in-repo")
        self.assertFalse((REPO_ROOT / "private-in-repo").exists())

    def test_baseline_run_id_reserved(self):
        # evals/baseline.json is the baseline (eval_compare.py), never a run's report.
        # Case variants too: macOS and Windows file systems ignore case by default.
        task = EvalTask("t1", "p", no_setup, [FinalTextGrader("ok")])
        for run_id in ("baseline", "Baseline", "BASELINE"):
            with self.subTest(run_id):
                with self.assertRaises(ValueError):
                    run_eval([task], lambda t, i: FakeModel([answer("ok")]), budget=BUDGET,
                             private_dir=self.private, run_id=run_id)
                with self.assertRaises(ValueError):
                    save_report(EvalReport(run_id=run_id, tasks=()), self.private)
        evals = self.private / "evals"
        names = [p.name.lower() for p in evals.iterdir()] if evals.exists() else []
        self.assertNotIn("baseline.json", names)

    def test_save_refuses_to_overwrite(self):
        report = self._report()
        path = save_report(report, self.private)
        before = path.read_text()
        with self.assertRaises(FileExistsError):
            save_report(report, self.private)
        self.assertEqual(path.read_text(), before)

    def test_save_refuses_symlinked_report(self):
        report = self._report()
        (self.private / "evals").mkdir(parents=True, exist_ok=True)
        target = self.tmp / "elsewhere.json"
        target.write_text("")
        (self.private / "evals" / f"{report.run_id}.json").symlink_to(target)
        with self.assertRaises(OSError):
            save_report(report, self.private)
        self.assertEqual(target.read_text(), "")


if __name__ == "__main__":
    unittest.main()
