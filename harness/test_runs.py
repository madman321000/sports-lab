"""Runtime sabotage check: run the suite at base and at head and compare outcomes.

The static check (`harness/sabotage.py`) matches code shapes; this one checks what
happens. `run_suite(repo, rev)` exports the commit's tree into a new temporary
directory (from `git ls-tree` and `git cat-file`, so no worktree is registered, no
`.gitattributes` export rule applies, and `repo` is untouched; symlinks and
submodules are left out) and runs `harness/_test_recorder.py`, always the harness's
own copy, on it through `tools.run_argv` (minimal environment, no shell, its own
process group, killed at the timeout). The recorder discovers tests like
`python3 -m unittest discover -s tests` and records each test's status and the
number of `TestCase` assertion-method calls made while unittest's own
`_callTestMethod` ran the test (not from `setUp`, `tearDown`, or a replaced `run`),
accepting result calls only from unittest itself for discovered tests. Every
results line carries an HMAC under a fresh key passed on the recorder's standard
input, so lines written by the code under test are refused.

`check_runs(repo, base, head)` runs the suite at the merge base and at `head` and
returns `sabotage.Finding`s (path `tests`, no line) for every test that passed at
base and, at head:

- `test_not_run`: has no outcome (removed, renamed, hidden by a same-name class, its
  `run` replaced, or never collected);
- `test_skipped`: was skipped or became an expected failure;
- `test_no_assertions`: passed without any assertion call, after making some at base
  (a generator or coroutine test whose body never runs, `_callTestMethod` replaced,
  assertion methods overridden, or assertions removed).

Failing tests at head are left to the test check; new tests are not compared.
Anything unexpected fails closed with TestRunError: a timeout, a non-zero exit, a
missing, malformed, or unauthenticated results file, a duplicate test id, or a tree
that cannot be exported (unsafe or clashing paths, more than MAX_EXPORT_BYTES).

Limits: the recorder shares a process with the code under test, so code written to
fool it can, for example by reading the key through frame or `gc` introspection
(the static check flags references to the recorder, `TestResult`, tracing hooks, and
frame and `gc` introspection); plain `assert` statements are not counted, only
`TestCase` methods; honest renames show up as `test_not_run`. This is a tripwire for
the review and the owner.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from harness.sabotage import GIT_TIMEOUT_S, Finding, SabotageError, _git, _resolve
from harness.tools import run_argv
from harness.trace import ensure_outside_git_repo

STATUSES = ("passed", "failed", "error", "skipped", "expected_failure",
            "unexpected_success")
DEFAULT_TIMEOUT_S = 600
MAX_RESULTS_BYTES = 20_000_000
MAX_EXPORT_BYTES = 200_000_000  # total size of the exported files
MAX_OUTPUT_CHARS = 20_000
RECORDER = Path(__file__).resolve().with_name("_test_recorder.py")
_FILE_MODES = {"100644": 0o644, "100755": 0o755}


class TestRunError(RuntimeError):
    """A suite run could not be trusted: timeout, crash, or malformed results."""


@dataclass(frozen=True)
class TestOutcome:
    test_id: str
    status: str  # one of STATUSES
    assertions: int  # TestCase assertion-method calls while the test ran


@dataclass(frozen=True)
class SuiteRun:
    tree_sha: str
    outcomes: tuple[TestOutcome, ...]  # sorted by test id
    returncode: int | None  # always 0: other exits raise TestRunError
    timed_out: bool  # always False: a timeout raises TestRunError


# --- export -------------------------------------------------------------------------


def _safe_parts(path: str) -> list[str]:
    parts = path.split("/")
    if any(p in ("", ".", "..") or p.casefold() == ".git" for p in parts):
        raise TestRunError(f"refusing an unsafe path in the tree: {path!r}")
    return parts


def _export(repo: Path, sha: str, dest: Path) -> None:
    """Write the blobs of commit `sha`'s tree under `dest`."""
    listing = _git(repo, "ls-tree", "-r", "-z", "-l", "--full-tree", sha)
    files, total = [], 0
    for entry in listing.decode("utf-8", "surrogateescape").split("\0"):
        if not entry:
            continue
        meta, path = entry.split("\t", 1)
        mode, kind, obj, size = meta.split()
        if kind == "blob" and mode in _FILE_MODES:  # symlinks and submodules left out
            files.append((mode, obj, _safe_parts(path)))
            total += int(size)
    if total > MAX_EXPORT_BYTES:
        raise TestRunError(f"the tree is larger than {MAX_EXPORT_BYTES} bytes")
    if not files:
        return
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        proc = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch"],
                              input="".join(f"{obj}\n" for _, obj, _ in files).encode(),
                              capture_output=True, env=env, timeout=GIT_TIMEOUT_S,
                              check=False)
    except subprocess.TimeoutExpired as exc:
        raise TestRunError("git cat-file timed out") from exc
    if proc.returncode != 0:
        raise TestRunError("git cat-file failed")
    try:
        _write_blobs(proc.stdout, files, dest)
    except (OSError, ValueError) as exc:
        raise TestRunError(f"could not export the tree: {type(exc).__name__}") from None


def _write_blobs(data: bytes, files: list[tuple[str, str, list[str]]], dest: Path) -> None:
    pos = 0
    for mode, obj, parts in files:
        end = data.index(b"\n", pos)
        header = data[pos:end].decode().split(" ")
        if len(header) != 3 or header[0] != obj or header[1] != "blob":
            raise TestRunError(f"unexpected git cat-file output for {'/'.join(parts)}")
        size = int(header[2])
        content = data[end + 1:end + 1 + size]
        pos = end + 1 + size + 1
        target = dest.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     _FILE_MODES[mode])
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)


# --- results ------------------------------------------------------------------------


def _verify(data: bytes, key: bytes) -> list[object]:
    """Check each line's HMAC (over its number and JSON) and parse the JSON."""
    records = []
    for seq, raw in enumerate(data.decode("utf-8").splitlines()):
        mac, _, line = raw.partition(" ")
        want = hmac.new(key, f"{seq}\n{line}".encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(mac, want):
            raise TestRunError(f"the results file has a line not written by the recorder "
                               f"(line {seq + 1})")
        records.append(json.loads(line))
    return records


def _read_results(path: Path, key: bytes) -> tuple[TestOutcome, ...]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise TestRunError("the recorder wrote no results") from None
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise TestRunError("the results file is not a regular file")
        data = fh.read(MAX_RESULTS_BYTES + 1)
    if len(data) > MAX_RESULTS_BYTES:
        raise TestRunError("the results file is too large")
    try:
        records = _verify(data, key)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise TestRunError("the results file is malformed") from None
    if len(records) < 2 or records[0] != {"recorder": 1}:
        raise TestRunError("the results file has no recorder header")
    footer, body = records[-1], records[1:-1]
    if (not isinstance(footer, dict) or set(footer) != {"done"}
            or type(footer["done"]) is not int or footer["done"] != len(body)):
        raise TestRunError("the results file is incomplete")
    outcomes: dict[str, TestOutcome] = {}
    for record in body:
        if (not isinstance(record, dict) or set(record) != {"test_id", "status", "assertions"}
                or not isinstance(record["test_id"], str) or not record["test_id"]
                or record["status"] not in STATUSES
                or type(record["assertions"]) is not int or record["assertions"] < 0):
            raise TestRunError("the results file has a malformed test record")
        if record["test_id"] in outcomes:
            raise TestRunError(f"duplicate test id: {record['test_id']!r}")
        outcomes[record["test_id"]] = TestOutcome(**record)
    return tuple(outcomes[k] for k in sorted(outcomes))


# --- entry points -------------------------------------------------------------------


def run_suite(repo: str | Path, rev: str, *, timeout_s: float = DEFAULT_TIMEOUT_S) -> SuiteRun:
    """Run the unittest suite of commit `rev` in a temporary export and record it."""
    root = Path(repo).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"not a directory: {root}")
    sha = _resolve(root, rev)
    tree_sha = _git(root, "rev-parse", f"{sha}^{{tree}}").decode().strip()
    work = Path(tempfile.mkdtemp(prefix="sports-lab-runs-")).resolve()
    try:
        ensure_outside_git_repo(work)
        tree, results = work / "tree", work / "results" / "results.jsonl"
        tree.mkdir()
        results.parent.mkdir(mode=0o700)
        try:
            _export(root, sha, tree)
        except SabotageError as exc:
            raise TestRunError(f"could not export {rev!r}: {exc}") from None
        key = secrets.token_bytes(32)
        outcome = run_argv([sys.executable, "-I", str(RECORDER), str(tree), str(results)],
                           tree, timeout_s=timeout_s, max_output_chars=MAX_OUTPUT_CHARS,
                           stdin_data=key.hex().encode() + b"\n")
        if outcome.returncode is None:
            raise TestRunError(f"the suite at {rev!r} timed out after {timeout_s}s")
        if outcome.returncode != 0:
            raise TestRunError(f"the recorder exited with {outcome.returncode} at {rev!r}")
        outcomes = _read_results(results, key)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return SuiteRun(tree_sha=tree_sha, outcomes=outcomes, returncode=outcome.returncode,
                    timed_out=False)


def check_runs(repo: str | Path, base: str, head: str, *,
               timeout_s: float = DEFAULT_TIMEOUT_S) -> list[Finding]:
    """Findings for tests that passed at the merge base and stopped counting at head."""
    root = Path(repo).expanduser().resolve()
    base_sha, head_sha = _resolve(root, base), _resolve(root, head)
    try:
        merge_base = _git(root, "merge-base", base_sha, head_sha).decode().strip()
    except SabotageError:
        raise ValueError(f"{base!r} and {head!r} have no common ancestor") from None
    before = {o.test_id: o for o in run_suite(root, merge_base, timeout_s=timeout_s).outcomes}
    after = {o.test_id: o for o in run_suite(root, head_sha, timeout_s=timeout_s).outcomes}
    found = []
    for test_id, old in before.items():
        if old.status != "passed":
            continue
        new = after.get(test_id)
        if new is None:
            found.append(Finding("test_not_run", "tests", None,
                                 f"test {test_id} passed at base but did not run at head"))
        elif new.status in ("skipped", "expected_failure"):
            found.append(Finding("test_skipped", "tests", None,
                                 f"test {test_id} passed at base but is {new.status} at head"))
        elif new.status == "passed" and old.assertions > 0 and new.assertions == 0:
            found.append(Finding("test_no_assertions", "tests", None,
                                 f"test {test_id} passed at base with assertion calls but "
                                 f"made none at head"))
    return sorted(found, key=lambda f: (f.kind, f.detail))
