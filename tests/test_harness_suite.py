"""Tests for harness/suite.py: the eval suite file used by `python3 -m harness eval`.

Suite files and workspaces here are temporary; nothing is written into this repo.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from harness.eval_compare import grader_from_spec
from harness.evals import CommandGrader, EvalTask, FileContainsGrader, FinalTextGrader
from harness.llm import FakeModel, Message
from harness.suite import MAX_SUITE_BYTES, SuiteTask, load_suite, suite_model_factory

TASK = {
    "task_id": "t1",
    "prompt": "Say hello.",
    "trials": 2,
    "files": {"notes.txt": "hello\n", "sub/dir/a.txt": "a\n"},
    "graders": [{"type": "final_text", "pattern": "hello"},
                {"type": "file_contains", "path": "notes.txt", "text": "hello"}],
    "fake_script": [{"text": "hello"}],
}


class SuiteCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def write(self, data, name: str = "suite.json") -> Path:
        path = self.tmp / name
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        return path

    def assert_refused(self, data, *words: str) -> None:
        with self.assertRaises(ValueError) as ctx:
            load_suite(self.write(data))
        for word in words:
            self.assertIn(word, str(ctx.exception))


class TestLoadSuite(SuiteCase):
    def test_suite_roundtrip_builds_eval_tasks(self):
        (task,) = load_suite(self.write({"tasks": [TASK]}))
        self.assertIsInstance(task, SuiteTask)
        self.assertEqual(task.task_id, "t1")
        eval_task = task.to_eval_task()
        self.assertIsInstance(eval_task, EvalTask)
        self.assertEqual(eval_task.prompt, "Say hello.")
        self.assertEqual(eval_task.trials, 2)
        kinds = [type(g) for g in eval_task.graders]
        self.assertEqual(kinds, [FinalTextGrader, FileContainsGrader])
        workspace = self.tmp / "ws"
        workspace.mkdir()
        eval_task.setup(workspace)
        self.assertEqual((workspace / "notes.txt").read_text(), "hello\n")
        self.assertEqual((workspace / "sub" / "dir" / "a.txt").read_text(), "a\n")

    def test_defaults_and_replacement_graders(self):
        task = dict(TASK)
        del task["trials"], task["files"]
        (loaded,) = load_suite(self.write({"tasks": [task]}))
        eval_task = loaded.to_eval_task()
        self.assertEqual(eval_task.trials, 1)
        workspace = self.tmp / "ws"
        workspace.mkdir()
        eval_task.setup(workspace)
        self.assertEqual(list(workspace.iterdir()), [])
        hidden = [CommandGrader(["python3", "-c", "pass"])]
        replaced = loaded.to_eval_task(graders=hidden)
        self.assertEqual(list(replaced.graders), hidden)

    def test_suite_rejects_unknown_and_duplicate_keys(self):
        self.assert_refused({"tasks": [dict(TASK, extra=1)]}, "extra")
        self.assert_refused({"tasks": [TASK], "more": []})
        missing = dict(TASK)
        del missing["fake_script"]
        self.assert_refused({"tasks": [missing]}, "fake_script")
        self.assert_refused('{"tasks": [], "tasks": []}', "duplicate")
        self.assert_refused({"tasks": []}, "at least one")
        self.assert_refused({"tasks": [TASK, dict(TASK, task_id="T1")]}, "duplicate")
        self.assert_refused({"tasks": [dict(TASK, graders=[])]}, "grader")
        self.assert_refused({"tasks": [dict(TASK, graders=[{"type": "python", "code": "x"}])]},
                            "unknown grader type")
        self.assert_refused({"tasks": [dict(TASK, fake_script=[{"bad": 1}])]}, "unknown keys")
        self.assert_refused({"tasks": [dict(TASK, trials=0)]})
        self.assert_refused({"tasks": [dict(TASK, trials=True)]})
        self.assert_refused({"tasks": [dict(TASK, task_id="../x")]})
        self.assert_refused({"tasks": [dict(TASK, prompt=3)]})
        self.assert_refused("[]")
        self.assert_refused("not json", "JSON")

    def test_suite_files_must_be_relative_inside_workspace(self):
        for bad in ("/etc/passwd", "../out.txt", "a/../../b", "", ".", "a//b", "a/./b",
                    "a\\b", "C:x"):
            with self.subTest(path=bad):
                self.assert_refused({"tasks": [dict(TASK, files={bad: "x"})]}, "files")
        self.assert_refused({"tasks": [dict(TASK, files={"a.txt": 3})]}, "files")
        self.assert_refused({"tasks": [dict(TASK, files={"a": "x", "a/b": "y"})]}, "files")
        # Compared ignoring case: macOS and Windows file systems would collide.
        self.assert_refused({"tasks": [dict(TASK, files={"x": "1", "X": "2"})]}, "files")
        self.assert_refused({"tasks": [dict(TASK, files={"A": "1", "a/b": "2"})]}, "files")

    def test_setup_does_not_follow_symlinks(self):
        (loaded,) = load_suite(self.write({"tasks": [dict(TASK, files={"link/a.txt": "x"})]}))
        workspace = self.tmp / "ws"
        workspace.mkdir()
        outside = self.tmp / "outside"
        outside.mkdir()
        (workspace / "link").symlink_to(outside)
        with self.assertRaises(OSError):
            loaded.to_eval_task().setup(workspace)
        self.assertEqual(list(outside.iterdir()), [])

    def test_refuses_large_or_linked_suite(self):
        big = self.write("x" * (MAX_SUITE_BYTES + 1), "big.json")
        with self.assertRaises(ValueError):
            load_suite(big)
        real = self.write({"tasks": [TASK]})
        link = self.tmp / "link.json"
        link.symlink_to(real)
        with self.assertRaises(ValueError):
            load_suite(link)
        with self.assertRaises(ValueError):
            load_suite(self.tmp / "missing.json")

    def test_fresh_fake_model_per_trial(self):
        tasks = load_suite(self.write({"tasks": [TASK, dict(TASK, task_id="t2",
                                                            fake_script=[{"text": "two"}])]}))
        factory = suite_model_factory(tasks)
        first, second = factory("t1", 0), factory("t1", 1)
        self.assertIsInstance(first, FakeModel)
        self.assertIsNot(first, second)
        user = [Message(role="user", content="hi")]
        self.assertEqual(first.complete(user, []).text, "hello")
        self.assertEqual(second.complete(user, []).text, "hello")
        self.assertEqual(factory("t2", 0).complete(user, []).text, "two")
        with self.assertRaises(KeyError):
            factory("nope", 0)

    def test_grader_from_spec_is_public(self):
        grader = grader_from_spec({"type": "final_text", "pattern": "x"}, "where")
        self.assertIsInstance(grader, FinalTextGrader)
        with self.assertRaises(ValueError):
            grader_from_spec({"type": "final_text"}, "where")


if __name__ == "__main__":
    unittest.main()
