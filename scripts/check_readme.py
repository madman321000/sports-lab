#!/usr/bin/env python3
"""Fail if README.md does not mention every top-level directory.

Directories count if they exist on disk and are not ignored by git. Hidden directories (.git, .githooks, ...) are skipped.
A directory counts as mentioned if README.md contains "<name>/".

Usage: check_readme.py [REPO_ROOT]   (default: the current directory)
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def top_level_dirs(root: Path) -> set[str]:
    dirs = set()
    for child in root.iterdir():
        if not child.is_dir() or child.name.startswith("."):
            continue
        ignored = subprocess.run(
            ["git", "-C", str(root), "check-ignore", "-q", child.name + "/"],
        ).returncode == 0
        if not ignored:
            dirs.add(child.name)
    return dirs


def missing_dirs(root: Path) -> list[str]:
    readme = root / "README.md"
    text = readme.read_text(encoding="utf-8") if readme.exists() else ""
    return sorted(d for d in top_level_dirs(root) if f"{d}/" not in text)


def main(argv: list[str]) -> int:
    root = Path(argv[1] if len(argv) > 1 else ".").resolve()
    if not (root / "README.md").exists():
        print("check_readme: README.md not found", file=sys.stderr)
        return 1
    missing = missing_dirs(root)
    if missing:
        print("check_readme: README.md does not mention: "
              + ", ".join(f"{d}/" for d in missing), file=sys.stderr)
        return 1
    print("check_readme: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
