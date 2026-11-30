"""Tests for harness/workspace.py: the private directory layout, run ids, and session
worktrees on `agent/<run-id>` branches. Every repo here is a temporary one."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness.ledger import Ledger
from harness.trace import IDENT_RE
from harness.workspace import (
    PRIVATE_LAYOUT,
    WorkspaceError,
    create_session_worktree,
    ensure_private_layout,
    new_run_id,
    remove_session_worktree,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

# Keep the developer's git environment (GIT_DIR from a hook, say) out of test repos.
GIT_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True, env=GIT_ENV)
    return proc.stdout.strip()


class TmpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def make_repo(self) -> Path:
        repo = self.tmp / "repo"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        (repo / "README.md").write_text("toy\n")
        git(repo, "add", "README.md")
        git(repo, "commit", "-q", "-m", "first")
        return repo


class TestPrivateLayout(TmpCase):
    def test_private_layout_created(self):
        root = self.tmp / "private"
        got = ensure_private_layout(root)
        self.assertEqual(got, root.resolve())
        self.assertEqual(PRIVATE_LAYOUT, ("data", "models", "traces", "notes", "notes/analysis",
                                          "evals", "graders", "reviews"))
        for sub in ("", *PRIVATE_LAYOUT):
            path = root / sub
            self.assertTrue(path.is_dir(), path)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700, path)
        # Idempotent, and it never touches existing content.
        (root / "notes" / "METHODS.md").write_text("keep\n")
        self.assertEqual(ensure_private_layout(root), root.resolve())
        self.assertEqual((root / "notes" / "METHODS.md").read_text(), "keep\n")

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
        (root / "traces").write_text("not a directory\n")
        with self.assertRaises(ValueError):
            ensure_private_layout(root)
        link_root = self.tmp / "link-root"
        os.symlink(elsewhere, link_root)
        with self.assertRaises(ValueError):
            ensure_private_layout(link_root)
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_private_root_inside_repo_refused(self):
        repo = self.make_repo()
        for root in (repo / "private", repo / "a" / "b", REPO_ROOT / "private-test-root"):
            with self.assertRaises(ValueError, msg=root):
                ensure_private_layout(root)
            self.assertFalse(root.exists(), root)
        self.assertFalse((repo / "a").exists())


class TestRunId(unittest.TestCase):
    def test_new_run_id_unique_and_valid(self):
        ids = {new_run_id() for _ in range(200)}
        self.assertEqual(len(ids), 200)
        for run_id in ids:
            self.assertRegex(run_id, IDENT_RE)
            self.assertNotIn("/", run_id)
            self.assertFalse(run_id.endswith(".lock"))
            self.assertNotIn("..", run_id)


class TestWorktree(TmpCase):
    def test_worktree_on_agent_branch(self):
        repo = self.make_repo()
        main_sha = git(repo, "rev-parse", "main")
        run_id = new_run_id()
        wt = create_session_worktree(repo, run_id, root=self.tmp / "worktrees")
        self.assertEqual(wt, (self.tmp / "worktrees" / run_id).resolve())
        self.assertNotIn(repo, wt.parents)
        self.assertEqual(git(wt, "rev-parse", "--abbrev-ref", "HEAD"), f"agent/{run_id}")
        self.assertEqual(git(wt, "rev-parse", "HEAD"), main_sha)
        self.assertEqual((wt / "README.md").read_text(), "toy\n")
        # The main checkout stays on main and clean.
        self.assertEqual(git(repo, "rev-parse", "--abbrev-ref", "HEAD"), "main")
        self.assertEqual(git(repo, "status", "--porcelain"), "")

    def test_worktree_default_root_is_beside_repo(self):
        repo = self.make_repo()
        run_id = new_run_id()
        wt = create_session_worktree(repo, run_id)
        self.assertEqual(wt, (self.tmp / "repo-worktrees" / run_id).resolve())
        self.assertTrue((wt / "README.md").is_file())

    def test_worktree_from_other_base(self):
        repo = self.make_repo()
        git(repo, "switch", "-q", "-c", "feature")
        (repo / "f.txt").write_text("f\n")
        git(repo, "add", "f.txt")
        git(repo, "commit", "-q", "-m", "feature")
        git(repo, "switch", "-q", "main")
        wt = create_session_worktree(repo, "run-b", base="feature", root=self.tmp / "wts")
        self.assertEqual(git(wt, "rev-parse", "HEAD"), git(repo, "rev-parse", "feature"))

    def test_worktree_refusals(self):
        repo = self.make_repo()
        root = self.tmp / "wts"
        for bad_id in ("", "a/b", "../x", "-x", "x.lock", "has space", "a" * 200, 5):
            with self.assertRaises((TypeError, ValueError), msg=bad_id):
                create_session_worktree(repo, bad_id, root=root)
        for bad_base in ("does-not-exist", "-b", "--force", ""):
            with self.assertRaises((ValueError, WorkspaceError), msg=bad_base):
                create_session_worktree(repo, "run-x", base=bad_base, root=root)
        # A root inside the repo (or any git working tree) is refused.
        with self.assertRaises(ValueError):
            create_session_worktree(repo, "run-x", root=repo / "wts")
        self.assertFalse((repo / "wts").exists())
        # Not a git repo.
        plain = self.tmp / "plain"
        plain.mkdir()
        with self.assertRaises(WorkspaceError):
            create_session_worktree(plain, "run-x", root=root)
        # Nothing above created a branch.
        self.assertEqual(git(repo, "branch", "--list", "agent/*"), "")
        # An existing branch or path is refused and left as it was.
        create_session_worktree(repo, "run-1", root=root)
        with self.assertRaises(WorkspaceError):
            create_session_worktree(repo, "run-1", root=self.tmp / "other")
        (root / "run-2").mkdir()
        with self.assertRaises(WorkspaceError):
            create_session_worktree(repo, "run-2", root=root)
        self.assertEqual(git(repo, "branch", "--list", "agent/run-2"), "")

    def test_unknown_base_error_names_base(self):
        repo = self.make_repo()
        with self.assertRaisesRegex(WorkspaceError, "does-not-exist"):
            create_session_worktree(repo, "run-x", base="does-not-exist", root=self.tmp / "wts")

    def test_caller_git_env_ignored(self):
        repo = self.make_repo()
        other = self.tmp / "other"
        other.mkdir()
        git(other, "init", "-q", "-b", "main")
        env = {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}
        with mock.patch.dict(os.environ, env):
            create_session_worktree(repo, "run-1", root=self.tmp / "wts")
        self.assertEqual(git(repo, "branch", "--list", "agent/run-1").strip(" *+"), "agent/run-1")
        self.assertEqual(git(other, "branch", "--list", "agent/*"), "")

    def test_worktree_add_runs_no_hooks(self):
        repo = self.make_repo()
        marker = self.tmp / "hook-ran"
        hook = repo / ".git" / "hooks" / "post-checkout"
        hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        hook.chmod(0o755)
        # Pin the hooks path so a global core.hooksPath cannot make this pass vacuously.
        git(repo, "config", "core.hooksPath", str(hook.parent))
        # Control: a plain worktree add does run the hook.
        git(repo, "worktree", "add", "-q", "-b", "control", str(self.tmp / "control"), "main")
        self.assertTrue(marker.exists())
        marker.unlink()
        create_session_worktree(repo, "run-1", root=self.tmp / "wts")
        self.assertFalse(marker.exists())

    def test_remove_keeps_branch(self):
        repo = self.make_repo()
        wt = create_session_worktree(repo, "run-1", root=self.tmp / "wts")
        (wt / "work.txt").write_text("agent work\n")
        git(wt, "add", "work.txt")
        git(wt, "commit", "-q", "-m", "agent work")
        work_sha = git(wt, "rev-parse", "HEAD")
        self.assertEqual(remove_session_worktree(repo, "run-1"), wt)
        self.assertFalse(wt.exists())
        self.assertEqual(git(repo, "rev-parse", "refs/heads/agent/run-1"), work_sha)
        self.assertNotIn(str(wt), git(repo, "worktree", "list", "--porcelain"))

    def test_remove_refuses_unknown_dirty_and_main(self):
        repo = self.make_repo()
        with self.assertRaises(WorkspaceError):
            remove_session_worktree(repo, "never-made")
        with self.assertRaises((TypeError, ValueError)):
            remove_session_worktree(repo, "../x")
        wt = create_session_worktree(repo, "run-1", root=self.tmp / "wts")
        (wt / "untracked.txt").write_text("unsaved\n")
        with self.assertRaises(WorkspaceError):
            remove_session_worktree(repo, "run-1")
        self.assertEqual((wt / "untracked.txt").read_text(), "unsaved\n")
        # A branch checked out in the main worktree is never removed.
        (wt / "untracked.txt").unlink()
        remove_session_worktree(repo, "run-1")
        git(repo, "switch", "-q", "agent/run-1")
        with self.assertRaises(WorkspaceError):
            remove_session_worktree(repo, "run-1")
        self.assertTrue((repo / "README.md").is_file())

    def test_run_id_is_valid_for_ledger_branch(self):
        repo = self.make_repo()
        run_id = new_run_id()
        create_session_worktree(repo, run_id, root=self.tmp / "wts")
        with Ledger(self.tmp / "private" / "ledger.db") as led:
            led.start_run(run_id, "task", branch=f"agent/{run_id}")
            self.assertEqual(led.get_run(run_id)["branch"], f"agent/{run_id}")


if __name__ == "__main__":
    unittest.main()
