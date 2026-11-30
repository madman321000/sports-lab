"""The independent review step: review records bound to a head, and their status.

A `Reviewer` has a `name` and `review(bundle, worktree) -> list[ReviewFinding]`. It
gets fresh context: a copy of the stored bundle without the trace path (so not the
author's messages or trace), and the worktree to read. A harness-driven reviewer uses
`reviewer_tools(worktree, private_dir)`, built on `reviewer_policy`: reads anywhere
inside the worktree, no writes, and only `python3 -m unittest` (DENY mode, so the
private directory, keys, and `.env` files stay unreadable). In M0b the real reviewer
is the Claude Code `pr-reviewer` subagent run by the owner; `parse_findings` reads
its verdict file (`{"reviewer": NAME, "findings": [{"severity", "path",
"summary"}]}`) and `FakeReviewer` stands in for tests.

`record_review(bundle, reviewer, *, worktree, private_dir)` requires `bundle` to be
exactly the bundle stored for its run, and `worktree` to have `agent/<run-id>`
checked out, clean (untracked files included), at the bundle's head, both before and
after the review. It then stores a `ReviewRecord` as its own file,
`<private>/reviews/<run-id>/review-<round>.json` (mode 0600, written whole through
a temporary file and a hard link, never overwritten; rounds count up from 1),
beside `bundle.json`, so rebuilding the bundle for a new head keeps earlier records
(owner decision, see the M0b spec). A reviewer that raises records nothing, and a
review that loses a race for its round raises `ReviewError`.

`review_status(bundle, head_sha, *, private_dir)` is `complete` only when the bundle
and the latest record are both for exactly `head_sha` and that record has no
blocker or major finding; otherwise `missing` (no record), `stale` (another head),
or `unresolved`. It also gives the round count and the latest record's finding
counts by severity, the only review facts that may leave the private directory.

Records are only as trustworthy as the private directory: anything that can write
there can forge one. Binding to the head stops stale reviews, not a hostile local
process.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import secrets
import stat
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from harness.bundle import _SHA_RE, ReviewBundle, bundle_dir, load_bundle
from harness.policy import ApprovalMode, Policy
from harness.sabotage import SabotageError, _git
from harness.tools import ToolRegistry, builtin_tools
from harness.trace import IDENT_RE, ensure_outside_git_repo
from harness.workspace import BRANCH_PREFIX, _check_run_id

SEVERITIES = ("blocker", "major", "minor")
STATES = ("missing", "stale", "unresolved", "complete")
RECORD_VERSION = 1
REVIEWER_COMMANDS = (("python3", "-m", "unittest"),)
MAX_SUMMARY_CHARS = 4000
MAX_RECORD_BYTES = 1_000_000
MAX_FINDINGS = 500
_RECORD_NAME_RE = re.compile(r"^review-([1-9][0-9]{0,5})\.json$")


class ReviewError(RuntimeError):
    """A review could not be recorded: the bundle, worktree, or reviewer output is wrong."""


@dataclass(frozen=True)
class ReviewFinding:
    severity: str  # one of SEVERITIES
    path: str
    summary: str  # private: stays in the review record

    def __post_init__(self) -> None:
        if self.severity not in SEVERITIES:
            raise ValueError(f"severity must be one of {SEVERITIES}: {self.severity!r}")
        if not isinstance(self.path, str) or len(self.path) > 1000:
            raise ValueError("finding path must be a string")
        if (not isinstance(self.summary, str) or not self.summary.strip()
                or len(self.summary) > MAX_SUMMARY_CHARS):
            raise ValueError(f"finding summary must be 1 to {MAX_SUMMARY_CHARS} characters")


@dataclass(frozen=True)
class ReviewRecord:
    reviewer: str
    run_id: str
    head_sha: str
    round: int
    findings: tuple[ReviewFinding, ...]
    completed_at: str  # ISO 8601, UTC

    def to_json(self) -> str:
        data = {"version": RECORD_VERSION, **dataclasses.asdict(self),
                "findings": [dataclasses.asdict(f) for f in self.findings]}
        return json.dumps(data, indent=1, sort_keys=True) + "\n"

    @classmethod
    def from_json(cls, text: str) -> "ReviewRecord":
        data = _loads(text, "review record")
        data = _keys(data, {"version", "reviewer", "run_id", "head_sha", "round", "findings",
                            "completed_at"}, "review record")
        if data["version"] != RECORD_VERSION or isinstance(data["version"], bool):
            raise ValueError(f"unsupported review record version: {data['version']!r}")
        try:
            run_id = _check_run_id(data["run_id"])
        except TypeError:
            raise ValueError("run_id must be a string") from None
        number = data["round"]
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            raise ValueError("round must be a positive integer")
        if not isinstance(data["head_sha"], str) or not _SHA_RE.match(data["head_sha"]):
            raise ValueError("head_sha must be a full commit id")
        stamp = data["completed_at"]
        try:
            if not isinstance(stamp, str) or datetime.fromisoformat(stamp).tzinfo is None:
                raise ValueError
        except ValueError:
            raise ValueError("completed_at must be an ISO 8601 time with a zone") from None
        return cls(reviewer=_reviewer_name(data["reviewer"]), run_id=run_id,
                   head_sha=data["head_sha"], round=number,
                   findings=_findings(data["findings"]), completed_at=stamp)


@dataclass(frozen=True)
class ReviewStatus:
    state: str  # one of STATES
    rounds: int
    blockers: int  # in the latest record
    majors: int
    minors: int

    @property
    def complete(self) -> bool:
        return self.state == "complete"


class Reviewer(Protocol):
    name: str

    def review(self, bundle: ReviewBundle, worktree: Path) -> list[ReviewFinding]: ...


class FakeReviewer:
    """Returns fixed findings and remembers what it was given (for tests)."""

    def __init__(self, findings: list[ReviewFinding], *, name: str = "fake") -> None:
        self.name = name
        self.findings = list(findings)
        self.calls: list[tuple[ReviewBundle, Path]] = []

    def review(self, bundle: ReviewBundle, worktree: Path) -> list[ReviewFinding]:
        self.calls.append((bundle, worktree))
        return list(self.findings)


# --- parsing ------------------------------------------------------------------------


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for key, value in pairs:
        if key in data:
            raise ValueError(f"duplicate key: {key!r}")
        data[key] = value
    return data


def _loads(text: str, what: str) -> Any:
    try:
        return json.loads(text, object_pairs_hook=_no_duplicates)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f"{what} is not valid JSON: {exc}") from None


def _keys(data: Any, want: set[str], what: str) -> dict[str, Any]:
    if not isinstance(data, dict) or set(data) != want:
        raise ValueError(f"{what} must be an object with keys {sorted(want)}")
    return data


def _reviewer_name(name: Any) -> str:
    if not isinstance(name, str) or not IDENT_RE.match(name):
        raise ValueError(f"reviewer name must be a simple identifier: {name!r}")
    return name


def _findings(items: Any) -> tuple[ReviewFinding, ...]:
    if not isinstance(items, list) or len(items) > MAX_FINDINGS:
        raise ValueError(f"findings must be a list of at most {MAX_FINDINGS}")
    return tuple(ReviewFinding(**_keys(item, {"severity", "path", "summary"}, "finding"))
                 for item in items)


def parse_findings(text: str) -> tuple[str, list[ReviewFinding]]:
    """(reviewer name, findings) from a verdict file's JSON text."""
    data = _keys(_loads(text, "verdict"), {"reviewer", "findings"}, "verdict")
    return _reviewer_name(data["reviewer"]), list(_findings(data["findings"]))


# --- the reviewer's sandbox (an allowlist, not a sandbox: see policy.py) --------------


def reviewer_policy(worktree: str | Path, private_dir: str | Path) -> Policy:
    """Read inside the worktree, write nothing, run only `python3 -m unittest`.

    `private_dir` is required (Policy treats None as "no private directory to deny"),
    and must be outside any git working tree.
    """
    # Path("") is ".", the current directory: not a private directory.
    if not isinstance(private_dir, (str, Path)) or str(private_dir).strip() in ("", "."):
        raise ValueError("reviewer_policy needs the private directory to deny")
    private = ensure_outside_git_repo(private_dir)
    return Policy(worktree, read_allow=["*"], write_allow=[], command_allow=REVIEWER_COMMANDS,
                  mode=ApprovalMode.DENY, private_dir=private)


def reviewer_tools(worktree: str | Path, private_dir: str | Path) -> ToolRegistry:
    registry = ToolRegistry()
    for tool in builtin_tools(worktree, reviewer_policy(worktree, private_dir)):
        registry.register(tool)
    return registry


# --- recording ----------------------------------------------------------------------


def _check_worktree(worktree: Path, bundle: ReviewBundle) -> None:
    try:
        top = Path(_git(worktree, "rev-parse", "--show-toplevel").decode().strip()).resolve()
        try:
            ref = _git(worktree, "symbolic-ref", "-q", "HEAD").decode().strip()
        except SabotageError:
            ref = ""
        head = _git(worktree, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
        status = _git(worktree, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                      "--ignore-submodules=none")
    except SabotageError as exc:
        raise ReviewError(f"cannot read the worktree {worktree}: {exc}") from None
    if top != worktree:
        raise ReviewError(f"{worktree} is not the top of a git worktree")
    if ref != f"refs/heads/{bundle.branch}":
        raise ReviewError(f"{bundle.branch} must be checked out in {worktree}")
    if head != bundle.head_sha:
        raise ReviewError(f"the worktree is at {head}, not the bundle's head {bundle.head_sha}")
    if status:
        raise ReviewError(f"the worktree {worktree} has uncommitted or untracked changes")


def _refuse_links(*paths: Path) -> None:
    for path in paths:
        if os.path.islink(path):
            raise ValueError(f"refusing a review path that is a symlink: {path}")


def record_review(bundle: ReviewBundle, reviewer: Reviewer, *, worktree: str | Path,
                  private_dir: str | Path,
                  clock: Callable[[], float] = time.time) -> ReviewRecord:
    """Run `reviewer` on the stored bundle and its worktree; store and return the record."""
    name = _reviewer_name(getattr(reviewer, "name", None))
    try:
        stored = load_bundle(private_dir, bundle.run_id)
    except FileNotFoundError:
        raise ReviewError(f"no bundle is stored for run {bundle.run_id}") from None
    if stored != bundle:
        raise ReviewError("the bundle differs from the one stored for this run; rebuild it")
    path = Path(worktree).expanduser().resolve()
    _check_worktree(path, bundle)
    found = reviewer.review(dataclasses.replace(bundle, trace_path=None), path)
    if (not isinstance(found, (list, tuple)) or len(found) > MAX_FINDINGS
            or not all(isinstance(f, ReviewFinding) for f in found)):
        raise ReviewError("the reviewer must return a list of ReviewFinding")
    _check_worktree(path, bundle)  # the review must not have changed what it reviewed
    number = len(load_reviews(private_dir, bundle.run_id)) + 1
    record = ReviewRecord(reviewer=name, run_id=bundle.run_id, head_sha=bundle.head_sha,
                          round=number, findings=tuple(found),
                          completed_at=datetime.fromtimestamp(clock(), tz=timezone.utc)
                          .isoformat())
    run_dir = bundle_dir(private_dir, bundle.run_id)
    target = run_dir / f"review-{number}.json"
    _refuse_links(run_dir.parent, run_dir)
    # Write a temporary file, then hard-link it to the final name: the record appears
    # whole or not at all, and linking fails rather than overwrite an existing round.
    tmp = run_dir / f".review-{number}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(record.to_json())
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp, target, follow_symlinks=False)
        except FileExistsError:
            raise ReviewError(f"round {number} was recorded by another review at the same "
                              f"time; record again") from None
        except OSError as exc:
            raise ReviewError(f"cannot record the review: the private directory must "
                              f"support hard links ({exc})") from None
    except BaseException:
        os.unlink(tmp)
        raise
    try:
        os.unlink(tmp)
    except OSError:
        pass  # the record is linked and complete; a leftover dot file is ignored on load
    return record


def _read_record(path: Path) -> ReviewRecord:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ValueError(f"cannot open review record {path}: {exc}") from None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"refusing a review record that is not a regular file: {path}")
        data = handle.read(MAX_RECORD_BYTES + 1)
    if len(data) > MAX_RECORD_BYTES:
        raise ValueError(f"review record is larger than {MAX_RECORD_BYTES} bytes: {path}")
    try:
        return ReviewRecord.from_json(data.decode("utf-8"))
    except UnicodeDecodeError:
        raise ValueError(f"review record is not UTF-8: {path}") from None


def load_reviews(private_dir: str | Path, run_id: str) -> tuple[ReviewRecord, ...]:
    """Every stored record for `run_id`, by round; empty when there are none."""
    run_dir = bundle_dir(private_dir, run_id)
    _refuse_links(run_dir.parent, run_dir)
    if not run_dir.exists():
        return ()
    numbered = {}
    for entry in os.listdir(run_dir):
        if not entry.startswith("review-"):
            continue
        match = _RECORD_NAME_RE.match(entry)
        if not match:
            raise ValueError(f"unexpected review file: {run_dir / entry}")
        numbered[int(match.group(1))] = run_dir / entry
    if sorted(numbered) != list(range(1, len(numbered) + 1)):
        raise ValueError(f"review rounds in {run_dir} are not 1..N: {sorted(numbered)}")
    records = []
    for number in sorted(numbered):
        record = _read_record(numbered[number])
        if record.round != number or record.run_id != run_id:
            raise ValueError(f"review record {numbered[number]} does not match its name")
        records.append(record)
    return tuple(records)


def review_status(bundle: ReviewBundle, head_sha: str, *,
                  private_dir: str | Path) -> ReviewStatus:
    """Whether `head_sha` has a completed review with no blocker or major finding."""
    if not isinstance(head_sha, str) or not _SHA_RE.match(head_sha):
        raise ValueError(f"head_sha must be a full commit id: {head_sha!r}")
    if bundle.branch != BRANCH_PREFIX + bundle.run_id:
        raise ValueError("the bundle's branch must be agent/<run-id>")
    records = load_reviews(private_dir, bundle.run_id)
    if not records:
        return ReviewStatus("missing", 0, 0, 0, 0)
    latest = records[-1]
    counts = [sum(f.severity == s for f in latest.findings) for s in SEVERITIES]
    if bundle.head_sha != head_sha or latest.head_sha != head_sha:
        state = "stale"
    elif counts[0] or counts[1]:
        state = "unresolved"
    else:
        state = "complete"
    return ReviewStatus(state, len(records), *counts)
