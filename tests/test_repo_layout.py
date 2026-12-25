"""Tests that the in-repo harness is gone: agent work runs through the owner's
external harness (docs/specs/rh-remove-in-repo-harness.md)."""

from __future__ import annotations

import ast
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def tracked_python_files() -> list[Path]:
    out = subprocess.run(["git", "-C", str(REPO_ROOT), "ls-files", "-z", "*.py"],
                         check=True, capture_output=True, text=True).stdout
    return [REPO_ROOT / name for name in out.split("\0") if name]


class TestInRepoHarnessRemoved(unittest.TestCase):
    def test_in_repo_harness_removed(self):
        out = subprocess.run(["git", "-C", str(REPO_ROOT), "ls-files", "--", "harness"],
                             check=True, capture_output=True, text=True).stdout
        self.assertEqual(out, "")

    def test_no_tracked_file_imports_harness(self):
        offenders = []
        for path in tracked_python_files():
            if not path.exists():
                continue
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
