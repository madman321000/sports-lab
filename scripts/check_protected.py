#!/usr/bin/env python3
"""Fail if changed paths touch protected files, unless the PR has the owner-only label.

Reads changed paths (one per line) on stdin, and the PR's label names as a JSON list
in the LABELS_JSON environment variable. Used by the `guards` CI job.

The same list is embedded in .github/workflows/approval.yml; tests keep them in sync.
"""

from __future__ import annotations

import json
import os
import sys

LABEL = "protected-change-approved"

# Entries ending in "/" protect a whole directory; others are exact paths.
PROTECTED = (
    ".github/",
    ".githooks/",
    ".claude/",
    "scripts/guard.py",
    "scripts/check_readme.py",
    "scripts/check_protected.py",
    ".gitignore",
    "AGENTS.md",
    "CLAUDE.md",
    # M1: the evaluation module, its fixtures, and the tests that prove it.
    "research/eval/",
    "tests/fixtures/nfl/",
    "tests/test_research_leakage.py",
    "tests/test_research_walkforward.py",
    "tests/test_research_baselines.py",
    # M0b gate modules, so agents cannot weaken their own gates.
    "harness/evals.py",
    "harness/eval_compare.py",
    "harness/sabotage.py",
    "harness/test_runs.py",
    "harness/_test_recorder.py",
    "harness/bundle.py",
    "harness/review.py",
    "harness/publish.py",
)


def protected_hits(paths: list[str]) -> list[str]:
    return [p for p in paths
            if any(p.startswith(e) if e.endswith("/") else p == e for e in PROTECTED)]


def main() -> int:
    paths = [line.strip() for line in sys.stdin if line.strip()]
    hits = protected_hits(paths)
    if not hits:
        print(f"check_protected: OK ({len(paths)} changed path(s), none protected)")
        return 0
    try:
        labels = json.loads(os.environ.get("LABELS_JSON", "[]"))
        if not isinstance(labels, list):
            raise ValueError("LABELS_JSON must be a JSON list")
    except ValueError as exc:
        print(f"check_protected: cannot read labels ({exc}); failing closed", file=sys.stderr)
        return 1
    print("check_protected: protected paths changed:")
    for p in hits:
        print(f"  - {p}")
    if LABEL in labels:
        print(f"check_protected: OK, label '{LABEL}' is present")
        return 0
    print(f"check_protected: FAIL, needs the owner-only label '{LABEL}'", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
