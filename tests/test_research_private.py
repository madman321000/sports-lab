"""Tests for research/private.py: the private directory layout, the refusal of paths
inside any git working tree, and run ids."""

from __future__ import annotations

import ast
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from research.private import (
    PRIVATE_LAYOUT,
    RUN_ID_RE,
    ensure_outside_git_repo,
    ensure_private_layout,
    new_run_id,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
GIT_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


class TmpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def make_repo(self) -> Path:
        repo = self.tmp / "repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"],
                       check=True, capture_output=True, env=GIT_ENV)
        return repo


class TestPrivateLayout(TmpCase):
    def test_private_layout_created(self):
        root = self.tmp / "private"
        got = ensure_private_layout(root)
        self.assertEqual(got, root.resolve())
        self.assertEqual(PRIVATE_LAYOUT, ("data", "models", "notes", "notes/analysis", "evals"))
        for sub in ("", *PRIVATE_LAYOUT):
            path = root / sub
            self.assertTrue(path.is_dir(), path)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700, path)
        (root / "notes" / "keep.md").write_text("keep\n")
        self.assertEqual(ensure_private_layout(root), root.resolve())
        self.assertEqual((root / "notes" / "keep.md").read_text(), "keep\n")

    def test_existing_private_dirs_are_tightened(self):
        root = self.tmp / "private"
        (root / "data").mkdir(parents=True)
        os.chmod(root / "data", 0o755)
        ensure_private_layout(root)
        self.assertEqual(stat.S_IMODE((root / "data").stat().st_mode), 0o700)

    def test_harness_only_folders_not_created(self):
        root = self.tmp / "private"
        ensure_private_layout(root)
        for name in ("traces", "graders", "reviews"):
            self.assertFalse((root / name).exists(), name)
        (root / "traces").mkdir()
        (root / "traces" / "old.jsonl").write_text("keep\n")
        ensure_private_layout(root)
        self.assertEqual((root / "traces" / "old.jsonl").read_text(), "keep\n")

    def test_private_layout_refuses_symlinks_and_files(self):
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        root = self.tmp / "private"
        root.mkdir()
        os.symlink(elsewhere, root / "data")
        with self.assertRaises(ValueError):
            ensure_private_layout(root)
        self.assertEqual(list(elsewhere.iterdir()), [])
        (root / "data").unlink()
        (root / "models").write_text("not a directory\n")
        with self.assertRaises(ValueError):
            ensure_private_layout(root)
        link_root = self.tmp / "link-root"
        os.symlink(elsewhere, link_root)
        with self.assertRaises(ValueError):
            ensure_private_layout(link_root)
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_private_root_inside_repo_refused(self):
        root = REPO_ROOT / "private-test-root"
        with self.assertRaises(ValueError):
            ensure_private_layout(root)
        self.assertFalse(root.exists())

    def test_private_root_inside_git_tree_refused(self):
        repo = self.make_repo()
        for root in (repo / "private", repo / "a" / "b"):
            with self.assertRaises(ValueError, msg=root):
                ensure_private_layout(root)
            self.assertFalse(root.exists(), root)
        self.assertFalse((repo / "a").exists())


class TestOutsideGitRepo(TmpCase):
    def test_allows_path_outside_repo(self):
        path = ensure_outside_git_repo(self.tmp / "private" / "evals" / "x.csv")
        self.assertEqual(path, (self.tmp / "private" / "evals" / "x.csv").resolve())

    def test_private_root_symlink_refused(self):
        target = self.tmp / "target"
        target.mkdir()
        link = self.tmp / "link"
        os.symlink(target, link)
        with self.assertRaises(ValueError):
            ensure_outside_git_repo(link)

    def test_this_repo_refused_even_without_a_git_entry(self):
        fake_repo = self.tmp / "fake-repo"
        fake_repo.mkdir()
        with mock.patch("research.private._REPO_ROOT", fake_repo):
            for path in (fake_repo, fake_repo / "private"):
                with self.assertRaisesRegex(ValueError, "inside this repository", msg=path):
                    ensure_outside_git_repo(path)

    def test_paths_in_this_repo_and_other_git_trees_refused(self):
        repo = self.make_repo()
        for path in (REPO_ROOT, REPO_ROOT / "x" / "y.csv", repo, repo / "x" / "y.csv"):
            with self.assertRaises(ValueError, msg=path):
                ensure_outside_git_repo(path)


class TestRunId(unittest.TestCase):
    def test_new_run_id_unique_and_valid(self):
        ids = {new_run_id() for _ in range(200)}
        self.assertEqual(len(ids), 200)
        for run_id in ids:
            self.assertRegex(run_id, RUN_ID_RE)
            self.assertRegex(run_id, r"^\d{8}T\d{6}Z-[0-9a-f]{8}$")

    def test_run_id_pattern(self):
        for good in ("m1-a", "A", "a_b-9", "x" * 64):
            self.assertRegex(good, RUN_ID_RE)
        for bad in ("", "-a", "_a", "a/b", "a.b", "a b", "x" * 65, "a\n"):
            self.assertIsNone(RUN_ID_RE.match(bad), repr(bad))


class TestNoHarnessImport(unittest.TestCase):
    def test_research_does_not_import_harness(self):
        offenders = []
        for path in sorted((REPO_ROOT / "research").rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    names = [node.module]
                if any(n == "harness" or n.startswith("harness.") for n in names):
                    offenders.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
