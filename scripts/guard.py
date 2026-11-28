#!/usr/bin/env python3
"""Guard against committing or pushing private material.

Checks a list of files (paths relative to the repo root) and fails on:
  - blocked path components (data/, models/, artifacts/, runs/, traces/, notes/)
  - blocked extensions (.pkl, .joblib, .pt, .onnx, .parquet, .duckdb, .db, .sqlite, ...)
  - blocked filenames (MODEL_CARD*, TRAINING_LOG*, METHODS*, .env*)
  - files larger than a size limit (default 1 MB)
Then runs a secret scan: gitleaks if installed, otherwise a basic regex scan.

Modes:
  guard.py --staged                 check the git index (pre-commit)
  guard.py --range <a>..<b>         check every file in every commit of a range (pre-push)
  guard.py FILE [FILE ...]          check files in the working tree

Size limit: --max-bytes N, or env SPORTS_LAB_GUARD_MAX_BYTES.
Exit code 0 = pass, 1 = blocked, 2 = usage error.
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import PurePosixPath

DEFAULT_MAX_BYTES = 1_000_000

BLOCKED_DIRS = {"data", "models", "artifacts", "runs", "traces", "notes"}

BLOCKED_EXTENSIONS = {
    ".pkl", ".pickle", ".joblib", ".pt", ".pth", ".onnx", ".h5", ".ckpt",
    ".safetensors", ".parquet", ".duckdb", ".db", ".sqlite", ".sqlite3",
}

BLOCKED_NAME_PATTERNS = ["MODEL_CARD*", "TRAINING_LOG*", "METHODS*", ".env*"]

# Basic fallback secret patterns. gitleaks is far more thorough.
SECRET_PATTERNS = [
    ("anthropic-key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}")),
    ("openai-key", re.compile(r"sk-(?:proj-)?[A-Za-z0-9]{32,}")),
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})\b")),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("private-key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----")),
    ("generic-secret-assignment", re.compile(
        r"(?i)\b(?:api[_-]?key|secret|token|password|passwd)\b\s*[:=]\s*['\"][A-Za-z0-9_\-/+=]{16,}['\"]")),
]


# ---------------------------------------------------------------- path rules

def path_violations(path: str) -> list[str]:
    """Return reasons this path is blocked by name, extension, or directory."""
    p = PurePosixPath(path)
    reasons = []
    for part in p.parts[:-1]:
        if part in BLOCKED_DIRS:
            reasons.append(f"blocked directory '{part}/'")
            break
    name = p.name
    lower = name.lower()
    for ext in BLOCKED_EXTENSIONS:
        if lower.endswith(ext):
            reasons.append(f"blocked extension '{ext}'")
            break
    for pat in BLOCKED_NAME_PATTERNS:
        if fnmatch.fnmatchcase(name, pat) or fnmatch.fnmatchcase(name.upper(), pat.upper()):
            reasons.append(f"blocked filename pattern '{pat}'")
            break
    return reasons


def scan_text_for_secrets(text: str) -> list[str]:
    """Return names of secret patterns found in text (never the matched value)."""
    return [name for name, rx in SECRET_PATTERNS if rx.search(text)]


# ------------------------------------------------------------- git helpers

def git(*args: str, input_bytes: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", *args], input=input_bytes, check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ).stdout


def staged_entries() -> list[tuple[str, int, bytes]]:
    """(path, size, content) for each added/copied/modified/renamed file in the index."""
    out = git("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z")
    entries = []
    for path in filter(None, out.decode().split("\0")):
        content = git("show", f":{path}")
        entries.append((path, len(content), content))
    return entries


def range_entries(rev_range: str) -> list[tuple[str, int, bytes]]:
    """(path, size, content) for every file at every commit in the range."""
    commits = git("rev-list", *rev_range.split()).decode().split()
    seen: dict[tuple[str, str], tuple[str, int, bytes]] = {}
    for commit in commits:
        tree = git("ls-tree", "-r", "-z", "--long", commit).decode()
        for line in filter(None, tree.split("\0")):
            meta, path = line.split("\t", 1)
            _mode, otype, sha, size = meta.split()
            if otype != "blob" or (path, sha) in seen:
                continue
            content = git("cat-file", "blob", sha)
            seen[(path, sha)] = (f"{path} @ {commit[:8]}", int(size), content)
    return list(seen.values())


def worktree_entries(paths: list[str]) -> list[tuple[str, int, bytes]]:
    entries = []
    for path in paths:
        with open(path, "rb") as fh:
            content = fh.read()
        entries.append((path, len(content), content))
    return entries


# ------------------------------------------------------------ secret scans

def run_gitleaks(mode: str, rev_range: str | None, entries) -> tuple[bool, str]:
    """Return (ok, summary). Uses gitleaks; never prints secret values (--redact)."""
    base = ["gitleaks", "--redact", "--no-banner", "--exit-code", "1"]
    if mode == "staged":
        cmd = base[:1] + ["git", "--staged"] + base[1:] + ["."]
    elif mode == "range":
        cmd = base[:1] + ["git", f"--log-opts={rev_range}"] + base[1:] + ["."]
    else:
        with tempfile.TemporaryDirectory() as tmp:
            for i, (_path, _size, content) in enumerate(entries):
                with open(os.path.join(tmp, f"f{i}"), "wb") as fh:
                    fh.write(content)
            res = subprocess.run(base[:1] + ["dir", tmp] + base[1:],
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return res.returncode == 0, res.stdout.decode(errors="replace")
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return res.returncode == 0, res.stdout.decode(errors="replace")


def regex_scan(entries) -> list[str]:
    problems = []
    for path, _size, content in entries:
        if b"\0" in content[:8000]:
            continue  # binary; caught by extension/size rules instead
        hits = scan_text_for_secrets(content.decode("utf-8", errors="replace"))
        for name in hits:
            problems.append(f"{path}: possible secret ({name})")
    return problems


# -------------------------------------------------------------------- main

def check(entries, max_bytes: int) -> list[str]:
    problems = []
    for path, size, _content in entries:
        clean = path.split(" @ ", 1)[0]
        for reason in path_violations(clean):
            problems.append(f"{path}: {reason}")
        if size > max_bytes:
            problems.append(f"{path}: {size} bytes exceeds limit of {max_bytes}")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--staged", action="store_true", help="check the git index")
    group.add_argument("--range", metavar="REVS",
                       help="rev-list spec, e.g. 'A..B' or 'SHA --not --remotes'")
    ap.add_argument("--max-bytes", type=int,
                    default=int(os.environ.get("SPORTS_LAB_GUARD_MAX_BYTES", DEFAULT_MAX_BYTES)))
    ap.add_argument("--no-secret-scan", action="store_true", help="skip the secret scan")
    ap.add_argument("files", nargs="*")
    args = ap.parse_args(argv)

    if args.staged:
        mode, entries = "staged", staged_entries()
    elif args.range:
        mode, entries = "range", range_entries(args.range)
    elif args.files:
        mode, entries = "files", worktree_entries(args.files)
    else:
        ap.print_usage(sys.stderr)
        return 2

    problems = check(entries, args.max_bytes)

    if not args.no_secret_scan and entries:
        if shutil.which("gitleaks"):
            print("guard: secret scan = gitleaks")
            ok, output = run_gitleaks(mode, args.range, entries)
            if not ok:
                problems.append("gitleaks reported findings (redacted):\n" + output)
        else:
            print("guard: secret scan = regex fallback (gitleaks not installed)")
            problems.extend(regex_scan(entries))

    if problems:
        print(f"guard: BLOCKED ({len(problems)} problem(s), {len(entries)} file(s) checked)",
              file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        print("Private material belongs in $SPORTS_LAB_PRIVATE_DIR. See PLAN.md Safeguards.",
              file=sys.stderr)
        return 1
    print(f"guard: OK ({len(entries)} file(s) checked)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
