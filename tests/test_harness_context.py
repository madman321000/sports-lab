"""Tests for harness/context.py: building the session system prompt.

Uses a fake repo root and a fake private directory in temporary directories, so no
real private notes are read.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from harness.context import DEFAULT_MAX_CHARS, build_system_prompt  # noqa: E402

RULES = "# AGENTS.md\n\nNever work on main.\n"
METHODS = "# Methods\n\n- method A: tried\n"


class ContextCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.repo = root / "repo"
        self.repo.mkdir()
        (self.repo / "AGENTS.md").write_text(RULES, encoding="utf-8")
        self.private = root / "private"
        (self.private / "notes").mkdir(parents=True)
        self.root = root

    def write_methods(self, text: str = METHODS) -> Path:
        path = self.private / "notes" / "METHODS.md"
        path.write_text(text, encoding="utf-8")
        return path

    def snapshot(self) -> dict[str, float]:
        return {str(p): p.stat().st_mtime for p in self.root.rglob("*")}


class TestContext(ContextCase):
    def test_includes_agents_md_and_task(self):
        prompt = build_system_prompt(self.repo, self.private, "run the tests")
        self.assertIn("Never work on main.", prompt)
        self.assertIn("run the tests", prompt)
        self.assertLess(prompt.index("Never work on main."), prompt.index("run the tests"))
        self.assertNotIn("Methods", prompt)

    def test_includes_methods_when_present(self):
        self.write_methods()
        prompt = build_system_prompt(self.repo, self.private, "run the tests")
        self.assertIn("method A: tried", prompt)
        self.assertLess(prompt.index("run the tests"), prompt.index("method A: tried"))

    def test_no_private_dir_skips_methods(self):
        prompt = build_system_prompt(self.repo, None, "t")
        self.assertIn("Never work on main.", prompt)
        self.assertIn("t", prompt)

    def test_truncation_marker(self):
        self.write_methods("x" * 5000)
        prompt = build_system_prompt(self.repo, self.private, "task", max_chars=1000)
        self.assertEqual(len(prompt), 1000)
        self.assertTrue(prompt.endswith("\n[truncated: prompt cut to 1000 chars]"))
        # Rules and task come first, so the tail (methods) is what gets cut.
        self.assertIn("Never work on main.", prompt)
        self.assertIn("task", prompt)

    def test_truncation_keeps_a_prefix(self):
        self.write_methods("y" * 3000)
        full = build_system_prompt(self.repo, self.private, "task", max_chars=10_000)
        cut = build_system_prompt(self.repo, self.private, "task", max_chars=500)
        kept = cut.rsplit("\n[truncated: ", 1)[0]
        self.assertTrue(full.startswith(kept))
        self.assertGreater(len(kept), 0)

    def test_prompt_at_limit_not_truncated(self):
        task = "task " * 40  # long enough that the prompt is over the minimum limit
        full = build_system_prompt(self.repo, None, task)
        same = build_system_prompt(self.repo, None, task, max_chars=len(full))
        self.assertEqual(same, full)
        self.assertNotIn("[truncated:", same)

    def test_default_limit(self):
        self.write_methods("z" * (DEFAULT_MAX_CHARS * 2))
        prompt = build_system_prompt(self.repo, self.private, "task")
        self.assertEqual(len(prompt), DEFAULT_MAX_CHARS)

    def test_missing_agents_md_raises(self):
        (self.repo / "AGENTS.md").unlink()
        with self.assertRaises(FileNotFoundError):
            build_system_prompt(self.repo, None, "t")

    def test_methods_symlink_refused(self):
        outside = self.root / "elsewhere.md"
        outside.write_text("not the notes", encoding="utf-8")
        os.symlink(outside, self.private / "notes" / "METHODS.md")
        with self.assertRaises(ValueError):
            build_system_prompt(self.repo, self.private, "t")

    def test_notes_dir_symlink_refused(self):
        other = self.root / "other-notes"
        other.mkdir()
        (other / "METHODS.md").write_text("escaped", encoding="utf-8")
        (self.private / "notes").rmdir()
        os.symlink(other, self.private / "notes")
        with self.assertRaises(ValueError):
            build_system_prompt(self.repo, self.private, "t")

    def test_methods_not_a_file_refused(self):
        (self.private / "notes" / "METHODS.md").mkdir()
        with self.assertRaises(ValueError):
            build_system_prompt(self.repo, self.private, "t")

    def test_private_dir_inside_git_repo_refused(self):
        subprocess.run(["git", "init", "-q", str(self.root / "gitrepo")], check=True)
        inside = self.root / "gitrepo" / "private"
        (inside / "notes").mkdir(parents=True)
        (inside / "notes" / "METHODS.md").write_text(METHODS, encoding="utf-8")
        with self.assertRaises(ValueError):
            build_system_prompt(self.repo, inside, "t")

    def test_invalid_arguments(self):
        with self.assertRaises(TypeError):
            build_system_prompt(self.repo, None, 3)
        with self.assertRaises(TypeError):
            build_system_prompt(self.repo, None, "t", max_chars=True)
        with self.assertRaises(ValueError):
            build_system_prompt(self.repo, None, "t", max_chars=10)

    def test_writes_nothing(self):
        self.write_methods()
        before = self.snapshot()
        build_system_prompt(self.repo, self.private, "t", max_chars=200)
        self.assertEqual(self.snapshot(), before)

    def test_large_methods_read_is_capped(self):
        # A huge notes file must not be read whole; the prompt is still exactly the cap.
        self.write_methods("m" * 2_000_000)
        prompt = build_system_prompt(self.repo, self.private, "t", max_chars=2000)
        self.assertEqual(len(prompt), 2000)
        self.assertIn("[truncated:", prompt)

    def test_real_repo_agents_md(self):
        prompt = build_system_prompt(REPO_ROOT, None, "t")
        self.assertIn("Hard rules", prompt)


if __name__ == "__main__":
    unittest.main()
