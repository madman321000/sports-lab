"""The local review bundle: what an independent reviewer and the owner look at.

`build_bundle(repo, run_id, base, private_dir)` checks that `repo` has branch
`agent/<run-id>` checked out with a clean tree (untracked files included), resolves
`base` and the head, and then runs the local checks from AGENTS.md on that head, in
the repo, through `tools.run_argv` (argv lists, no shell, minimal environment,
timeout, Python with `-B` so no bytecode is written):

- `tests`: `python3 -m unittest discover -s tests -v`;
- `guard_range`: `python3 scripts/guard.py --range=<base>..<head>`;
- `guard_tree`: `python3 scripts/guard.py --no-secret-scan -- <every tracked file>`;
- `readme`: `python3 scripts/check_readme.py`;
- `protected`: `python3 scripts/check_protected.py`, with the names changed since the
  merge base on standard input and no labels.

Each becomes a `CheckResult` with its exit code (None on a timeout), pass and fail
counts, and full output. For `tests` the counts come from unittest's last summary
on standard error (`parse_unittest_counts`); output that is cut at the size cap,
has no summary, or has text after the summary counts as one failure. For the other
checks a check passes or fails as a whole. It then runs the sabotage checks on the
merge base and the head: `sabotage.check_diff` (static) and `test_runs.check_runs`
(runtime); their findings go into `sabotage_findings`, sorted. A runtime check that cannot be trusted
(`TestRunError`) fails the whole build with `BundleError`, as does a head or tree
that changed while the checks ran.

The checks are the head's own scripts and tests, run on the owner's machine as CI
runs them. A head that edits the scripts touches protected paths, which the
`protected` check and the `protected_path` finding report. This is not a sandbox.

The bundle also holds the diff from the merge base (capped), its file and line
counts, optional eval and hidden-grader count summaries (name to non-negative
count), and the session's trace path when `<private>/traces/<run-id>.jsonl` exists.
Building writes nothing. `write_bundle` stores it as
`<private>/reviews/<run-id>/bundle.json` (directories 0700, file 0600, atomic
replace, symlinks and bundles over the size cap refused, never inside a git working
tree) and `load_bundle` reads
it back strictly (regular file, size-capped, exact keys and types). Full outputs and
the diff stay in the bundle; only counts may leave it (module 6, the publish step).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from harness.sabotage import KINDS, Finding, SabotageError, _git, _resolve, check_diff
from harness.test_runs import TestRunError, check_runs
from harness.tools import run_argv
from harness.trace import ensure_outside_git_repo
from harness.workspace import BRANCH_PREFIX, _check_run_id, ensure_private_layout

BUNDLE_VERSION = 1
BUNDLE_NAME = "bundle.json"
CHECK_NAMES = ("tests", "guard_range", "guard_tree", "readme", "protected")
DEFAULT_CHECK_TIMEOUT_S = 900
DEFAULT_RUN_TIMEOUT_S = 600
MAX_CHECK_OUTPUT_CHARS = 4_000_000  # per check, split between stdout and stderr
MAX_DIFF_CHARS = 8_000_000
MAX_BUNDLE_BYTES = 64_000_000

_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_SUMMARY_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_RAN_RE = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)
_RESULT_RE = re.compile(r"^(OK|FAILED)(?: \(([^)\n]*)\))?$", re.MULTILINE)
_COUNT_KEYS = ("failures", "errors", "skipped", "expected failures", "unexpected successes")


class BundleError(RuntimeError):
    """A bundle could not be built: wrong branch, dirty tree, or an untrusted run."""


@dataclass(frozen=True)
class CheckResult:
    name: str  # one of CHECK_NAMES
    argv: tuple[str, ...]
    exit_code: int | None  # None when the check timed out
    passed: int
    failed: int
    output: str  # full output; never leaves the bundle

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and self.failed == 0


@dataclass(frozen=True)
class ReviewBundle:
    run_id: str
    branch: str
    base_sha: str
    head_sha: str
    diff_stat: dict[str, int]  # files, insertions, deletions
    diff: str
    checks: dict[str, CheckResult]  # in CHECK_NAMES order
    sabotage_findings: tuple[Finding, ...]
    eval_summary: dict[str, int] | None
    hidden_summary: dict[str, int] | None
    trace_path: str | None

    @property
    def checks_ok(self) -> bool:
        return all(check.ok for check in self.checks.values())

    def to_json(self) -> str:
        data = {
            "version": BUNDLE_VERSION,
            "run_id": self.run_id,
            "branch": self.branch,
            "base_sha": self.base_sha,
            "head_sha": self.head_sha,
            "diff_stat": dict(self.diff_stat),
            "diff": self.diff,
            "checks": {name: {**asdict(check), "argv": list(check.argv)}
                       for name, check in self.checks.items()},
            "sabotage_findings": [asdict(f) for f in self.sabotage_findings],
            "eval_summary": self.eval_summary,
            "hidden_summary": self.hidden_summary,
            "trace_path": self.trace_path,
        }
        return json.dumps(data, indent=1, sort_keys=True) + "\n"

    @classmethod
    def from_json(cls, text: str) -> "ReviewBundle":
        try:
            data = json.loads(text, object_pairs_hook=_no_duplicates)
        except (json.JSONDecodeError, RecursionError) as exc:
            raise ValueError(f"bundle is not valid JSON: {exc}") from None
        return _bundle_from_data(data)


# --- validation ---------------------------------------------------------------------


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for key, value in pairs:
        if key in data:
            raise ValueError(f"duplicate key in bundle: {key!r}")
        data[key] = value
    return data


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _keys(data: Any, want: set[str], what: str) -> dict[str, Any]:
    if not isinstance(data, dict) or set(data) != want:
        raise ValueError(f"{what} must be an object with keys {sorted(want)}")
    return data


def _summary(value: Any, what: str) -> dict[str, int] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or not all(
            isinstance(k, str) and _SUMMARY_KEY_RE.match(k) and _is_count(v)
            for k, v in value.items()):
        raise ValueError(f"{what} must map simple names to non-negative counts")
    return dict(value)


def _sha(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _SHA_RE.match(value):
        raise ValueError(f"{what} must be a full commit id")
    return value


def _check_from_data(name: str, data: Any) -> CheckResult:
    data = _keys(data, {"name", "argv", "exit_code", "passed", "failed", "output"},
                 f"check {name}")
    if data["name"] != name:
        raise ValueError(f"check {name} has the wrong name")
    argv = data["argv"]
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise ValueError(f"check {name} argv must be a non-empty list of strings")
    code = data["exit_code"]
    if code is not None and (not isinstance(code, int) or isinstance(code, bool)):
        raise ValueError(f"check {name} exit_code must be an integer or null")
    if not (_is_count(data["passed"]) and _is_count(data["failed"])):
        raise ValueError(f"check {name} counts must be non-negative integers")
    if not isinstance(data["output"], str):
        raise ValueError(f"check {name} output must be a string")
    return CheckResult(name, tuple(argv), code, data["passed"], data["failed"], data["output"])


def _finding_from_data(data: Any) -> Finding:
    data = _keys(data, {"kind", "path", "line", "detail"}, "finding")
    line = data["line"]
    if (data["kind"] not in KINDS or not isinstance(data["path"], str)
            or not isinstance(data["detail"], str)
            or (line is not None and (not isinstance(line, int) or isinstance(line, bool)
                                      or line < 1))):
        raise ValueError(f"invalid finding: {data!r}")
    return Finding(data["kind"], data["path"], line, data["detail"])


def _bundle_from_data(data: Any) -> ReviewBundle:
    data = _keys(data, {"version", "run_id", "branch", "base_sha", "head_sha", "diff_stat",
                        "diff", "checks", "sabotage_findings", "eval_summary",
                        "hidden_summary", "trace_path"}, "bundle")
    if data["version"] != BUNDLE_VERSION or isinstance(data["version"], bool):
        raise ValueError(f"unsupported bundle version: {data['version']!r}")
    try:
        run_id = _check_run_id(data["run_id"])
    except TypeError:
        raise ValueError("run_id must be a string") from None
    if data["branch"] != BRANCH_PREFIX + run_id:
        raise ValueError("branch must be agent/<run-id>")
    stat_data = _keys(data["diff_stat"], {"files", "insertions", "deletions"}, "diff_stat")
    if not all(_is_count(v) for v in stat_data.values()):
        raise ValueError("diff_stat counts must be non-negative integers")
    if not isinstance(data["diff"], str):
        raise ValueError("diff must be a string")
    checks = _keys(data["checks"], set(CHECK_NAMES), "checks")
    findings = data["sabotage_findings"]
    if not isinstance(findings, list):
        raise ValueError("sabotage_findings must be a list")
    trace = data["trace_path"]
    if trace is not None and not isinstance(trace, str):
        raise ValueError("trace_path must be a string or null")
    return ReviewBundle(
        run_id=run_id, branch=data["branch"],
        base_sha=_sha(data["base_sha"], "base_sha"), head_sha=_sha(data["head_sha"], "head_sha"),
        diff_stat={k: stat_data[k] for k in ("files", "insertions", "deletions")},
        diff=data["diff"],
        checks={name: _check_from_data(name, checks[name]) for name in CHECK_NAMES},
        sabotage_findings=tuple(_finding_from_data(f) for f in findings),
        eval_summary=_summary(data["eval_summary"], "eval_summary"),
        hidden_summary=_summary(data["hidden_summary"], "hidden_summary"),
        trace_path=trace)


# --- checks -------------------------------------------------------------------------


def parse_unittest_counts(text: str) -> tuple[int, int] | None:
    """(passed, failed) from the last unittest summary in `text`, or None if none.

    Failed counts failures, errors, and unexpected successes; skipped tests and
    expected failures are neither. A run of no tests, counts that do not add up, or
    any text after the summary (such as the output cap's truncation marker) gives None.
    """
    runs = list(_RAN_RE.finditer(text))
    if not runs:
        return None
    last = runs[-1]
    result = _RESULT_RE.search(text, last.end())
    # The summary must end the output: text after it (an output-cap marker, or a
    # summary printed later by the code under test) means it cannot be trusted.
    if result is None or text[result.end():].strip():
        return None
    counts = dict.fromkeys(_COUNT_KEYS, 0)
    for part in filter(None, (p.strip() for p in (result.group(2) or "").split(","))):
        key, sep, value = part.partition("=")
        if not sep or key not in counts or not value.isdigit():
            return None
        counts[key] = int(value)
    ran = int(last.group(1))
    passed = ran - sum(counts.values())
    failed = counts["failures"] + counts["errors"] + counts["unexpected successes"]
    if ran == 0 or passed < 0 or (result.group(1) == "FAILED") != (failed > 0):
        return None
    return passed, failed


def _run_check(name: str, argv: list[str], root: Path, timeout_s: float,
               stdin: bytes | None = None) -> CheckResult:
    outcome = run_argv(argv, root, timeout_s=timeout_s,
                       max_output_chars=MAX_CHECK_OUTPUT_CHARS, stdin_data=stdin)
    output = f"--- stdout ---\n{outcome.stdout}\n--- stderr ---\n{outcome.stderr}"
    code = outcome.returncode
    if name == "tests":
        passed, failed = parse_unittest_counts(outcome.stderr) or (0, 1)
        if code != 0 and failed == 0:
            failed = 1
    else:
        passed, failed = (1, 0) if code == 0 else (0, 1)
    return CheckResult(name, tuple(argv), code, passed, failed, output)


def _run_checks(root: Path, base_sha: str, head_sha: str, merge_base: str,
                timeout_s: float) -> dict[str, CheckResult]:
    py = [sys.executable, "-B"]
    files = [os.fsdecode(p) for p in _git(root, "ls-files", "-z").split(b"\0") if p]
    changed = _git(root, "diff", "--name-only", "--no-renames", "-z", merge_base, head_sha)
    names = b"\n".join(p for p in changed.split(b"\0") if p) + b"\n"
    specs = [
        ("tests", [*py, "-m", "unittest", "discover", "-s", "tests", "-v"], None),
        ("guard_range", [*py, "scripts/guard.py", f"--range={base_sha}..{head_sha}"], None),
        ("guard_tree", [*py, "scripts/guard.py", "--no-secret-scan", "--", *files], None),
        ("readme", [*py, "scripts/check_readme.py"], None),
        ("protected", [*py, "scripts/check_protected.py"], names),
    ]
    return {name: _run_check(name, argv, root, timeout_s, stdin)
            for name, argv, stdin in specs}


# --- build --------------------------------------------------------------------------


def _toplevel(repo: str | Path) -> Path:
    path = Path(repo).expanduser().resolve()
    if not path.is_dir():
        raise ValueError(f"not a directory: {path}")
    try:
        return Path(_git(path, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    except SabotageError as exc:
        raise ValueError(f"not a git repository: {path}") from exc


def _state(root: Path) -> tuple[str, bytes]:
    """The checked-out ref and the porcelain status (untracked files included)."""
    try:
        ref = _git(root, "symbolic-ref", "-q", "HEAD").decode().strip()
    except SabotageError:
        ref = ""  # detached
    status = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                  "--ignore-submodules=none")
    return ref, status


def _diff_stat(root: Path, merge_base: str, head_sha: str) -> dict[str, int]:
    out = _git(root, "diff", "--numstat", "--no-renames", "-z", "--no-ext-diff",
               merge_base, head_sha)
    files = insertions = deletions = 0
    for entry in filter(None, out.split(b"\0")):
        added, deleted, _ = entry.split(b"\t", 2)
        files += 1
        insertions += int(added) if added.isdigit() else 0  # "-" for binary files
        deletions += int(deleted) if deleted.isdigit() else 0
    return {"files": files, "insertions": insertions, "deletions": deletions}


def _trace_path(private: Path, run_id: str) -> str | None:
    path = private / "traces" / f"{run_id}.jsonl"
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return str(path) if stat.S_ISREG(info.st_mode) else None


def build_bundle(repo: str | Path, run_id: str, base: str, private_dir: str | Path, *,
                 eval_summary: dict[str, int] | None = None,
                 hidden_summary: dict[str, int] | None = None,
                 timeout_s: float = DEFAULT_CHECK_TIMEOUT_S,
                 run_timeout_s: float = DEFAULT_RUN_TIMEOUT_S) -> ReviewBundle:
    """Run the local checks and the sabotage checks on `agent/<run_id>`; write nothing."""
    _check_run_id(run_id)
    eval_summary = _summary(eval_summary, "eval_summary")
    hidden_summary = _summary(hidden_summary, "hidden_summary")
    private = ensure_outside_git_repo(private_dir)
    root = _toplevel(repo)
    branch = BRANCH_PREFIX + run_id
    ref, status = _state(root)
    if ref != f"refs/heads/{branch}":
        raise BundleError(f"{branch} must be checked out in {root} (found {ref or 'detached'})")
    if status:
        raise BundleError(f"the tree in {root} has uncommitted or untracked changes; "
                          f"commit the session first")
    base_sha, head_sha = _resolve(root, base), _resolve(root, "HEAD")
    try:
        merge_base = _git(root, "merge-base", base_sha, head_sha).decode().strip()
    except SabotageError:
        raise ValueError(f"{base!r} and {branch} have no common ancestor") from None
    diff = _git(root, "diff", "--no-ext-diff", "--no-textconv", "--no-color",
                merge_base, head_sha).decode("utf-8", "replace")
    if len(diff) > MAX_DIFF_CHARS:
        diff = diff[:MAX_DIFF_CHARS] + f"\n[truncated {len(diff) - MAX_DIFF_CHARS} chars]"
    checks = _run_checks(root, base_sha, head_sha, merge_base, timeout_s)
    if _state(root) != (ref, b"") or _resolve(root, "HEAD") != head_sha:
        raise BundleError("the head or the tree changed while the checks ran")
    findings = list(check_diff(root, base_sha, head_sha))
    try:
        findings += check_runs(root, base_sha, head_sha, timeout_s=run_timeout_s)
    except TestRunError as exc:
        raise BundleError(f"the runtime sabotage check failed: {exc}") from None
    return ReviewBundle(
        run_id=run_id, branch=branch, base_sha=base_sha, head_sha=head_sha,
        diff_stat=_diff_stat(root, merge_base, head_sha), diff=diff, checks=checks,
        sabotage_findings=tuple(sorted(findings, key=lambda f: (f.kind, f.path, f.line or 0,
                                                                f.detail))),
        eval_summary=eval_summary, hidden_summary=hidden_summary,
        trace_path=_trace_path(private, run_id))


# --- storage ------------------------------------------------------------------------


def bundle_dir(private_dir: str | Path, run_id: str) -> Path:
    """`<private>/reviews/<run-id>`; the private directory must be outside any git tree."""
    _check_run_id(run_id)
    return ensure_outside_git_repo(private_dir) / "reviews" / run_id


def _refuse_links(*paths: Path) -> None:
    for path in paths:
        if os.path.islink(path):
            raise ValueError(f"refusing a bundle path that is a symlink: {path}")


def write_bundle(bundle: ReviewBundle, private_dir: str | Path) -> Path:
    """Write `bundle` to `<private>/reviews/<run-id>/bundle.json`, replacing any old one."""
    text = bundle.to_json()
    ReviewBundle.from_json(text)  # never store a bundle that would not load
    if len(text.encode("utf-8")) > MAX_BUNDLE_BYTES:
        raise ValueError(f"bundle is larger than {MAX_BUNDLE_BYTES} bytes; not writing it")
    root = ensure_private_layout(private_dir)
    run_dir = bundle_dir(root, bundle.run_id)
    target = run_dir / BUNDLE_NAME
    _refuse_links(run_dir)
    try:
        os.mkdir(run_dir, 0o700)
    except FileExistsError:
        pass
    if not stat.S_ISDIR(os.lstat(run_dir).st_mode):
        raise ValueError(f"refusing a bundle directory that is not a directory: {run_dir}")
    os.chmod(run_dir, 0o700)
    _refuse_links(target)
    if os.path.lexists(target) and not stat.S_ISREG(os.lstat(target).st_mode):
        raise ValueError(f"refusing a bundle file that is not a regular file: {target}")
    tmp = run_dir / f".{BUNDLE_NAME}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    return target


def load_bundle(private_dir: str | Path, run_id: str) -> ReviewBundle:
    """Read `<private>/reviews/<run-id>/bundle.json` back; FileNotFoundError if absent."""
    run_dir = bundle_dir(private_dir, run_id)
    target = run_dir / BUNDLE_NAME
    _refuse_links(run_dir.parent, run_dir, target)
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if isinstance(exc, FileNotFoundError):
            raise
        raise ValueError(f"cannot open bundle {target}: {exc}") from None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"refusing a bundle file that is not a regular file: {target}")
        if info.st_size > MAX_BUNDLE_BYTES:
            raise ValueError(f"bundle is larger than {MAX_BUNDLE_BYTES} bytes: {target}")
        data = handle.read(MAX_BUNDLE_BYTES + 1)
    if len(data) > MAX_BUNDLE_BYTES:
        raise ValueError(f"bundle is larger than {MAX_BUNDLE_BYTES} bytes: {target}")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"bundle is not UTF-8: {target}") from None
    bundle = ReviewBundle.from_json(text)
    if bundle.run_id != run_id:
        raise ValueError(f"bundle {target} is for run {bundle.run_id}, not {run_id}")
    return bundle
