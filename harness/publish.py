"""The sanitized publish step, run by the owner in their own terminal.

It is never registered as an agent tool: it pushes and opens a PR with the owner's
git and `gh` credentials. Git and `gh` run as argv lists (no shell), without the
caller's `GIT_*` variables, with timeouts.

`commit_session(worktree, run_id, message=None)` commits everything in the worktree
on `agent/<run-id>` with `git add -A` and `git commit` (hooks run; never
`--no-verify`). The message is a template (`Agent session <run-id>`) or one short
line that passes `check_sanitized`, never agent text. `core.hooksPath` must be
`.githooks`, so the pre-commit guard runs.

`publish(repo, run_id, private_dir, *, git, gh, remote, base, dry_run)` collects
every reason to refuse before anything leaves the machine, and refuses when any
holds: `agent/<run-id>` is not checked out; the tree has uncommitted or untracked
changes; `core.hooksPath` is not `.githooks` or its `pre-push` hook is missing; no
bundle is stored, or it is for another head; a local check in the bundle failed
(the `protected` check included, so agent changes to protected paths never publish);
a sabotage finding is not acknowledged by the owner for this head; the bundle's
hidden-grader summary counts any `failed`, `regressed`, or `missing`, or its eval
summary counts any `regressed` or `missing` (failing eval trials alone are allowed:
the baseline comparison decides); or `review.review_status` is not `complete` for
the current head. Otherwise it pushes exactly the reviewed head to
`refs/heads/agent/<run-id>` on `remote` (no force, so the pre-push hook runs) and runs
`gh pr create` with a title and body built by `pr_title` and `pr_body` from counts
only, read by `gh` from standard input. With `dry_run` it refuses the same way but
only returns what it would push and the PR text. It never posts `/approve`, labels,
comments, or merges.

Owner acknowledgements of sabotage findings live in
`<private>/reviews/<run-id>/acknowledged.json` (`acknowledge`, `load_acknowledged`),
bound to the bundle's head and naming findings by `finding_id`, a hash of the
finding. Agents cannot write there: the agent policy denies the private directory.

`check_sanitized(text)` raises ValueError for decimals, percentages, and metric words.
It is a second line of defence behind the counts-only templates.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from harness.bundle import ReviewBundle, bundle_dir, load_bundle
from harness.review import SEVERITIES, ReviewRecord, load_reviews, review_status
from harness.sabotage import KINDS, Finding
from harness.workspace import BRANCH_PREFIX, _check_run_id

HOOKS_PATH = ".githooks"
GIT_TIMEOUT_S = 60
HOOK_TIMEOUT_S = 600  # commit and push run the guard hooks
GH_TIMEOUT_S = 120
ACK_NAME = "acknowledged.json"
ACK_VERSION = 1
MAX_ACK_BYTES = 1_000_000
MAX_MESSAGE_CHARS = 100
EVAL_BLOCKING = ("regressed", "missing")
HIDDEN_BLOCKING = ("failed", "regressed", "missing")

_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
_URL_RE = re.compile(r"^https://\S+/pull/[0-9]+$")
_DECIMAL_RE = re.compile(r"[0-9]*\.[0-9]+")
_PERCENT_RE = re.compile(r"%|\bper ?cent\b", re.IGNORECASE)
_METRIC_WORDS = (
    "accuracy", "precision", "recall", "f1", "auc", "roc", "rmse", "mse", "mae", "mape",
    "r2", "r-squared", "logloss", "log-loss", "loss", "brier", "calibration", "calibrated",
    "importance", "importances", "weight", "weights", "coefficient", "coefficients",
    "sharpe", "roi", "metric", "metrics", "score", "scores", "error rate", "mean absolute",
    "correlation", "variance", "std", "p-value", "confidence interval", "edge",
)
_METRIC_RE = re.compile(r"\b(?:" + "|".join(re.escape(w) for w in _METRIC_WORDS) + r")\b",
                        re.IGNORECASE)


class PublishError(RuntimeError):
    """Publishing was refused or failed; `reasons` lists every reason found."""

    def __init__(self, reasons: Iterable[str]) -> None:
        self.reasons = list(reasons)
        super().__init__("publish refused:\n" + "\n".join(f"- {r}" for r in self.reasons))


@dataclass(frozen=True)
class PublishResult:
    run_id: str
    branch: str
    head_sha: str
    title: str
    body: str
    push_argv: tuple[str, ...]
    pr_argv: tuple[str, ...]
    pushed: bool
    pr_url: str | None
    dry_run: bool


# --- sanitizing ---------------------------------------------------------------------


def check_sanitized(text: str) -> None:
    """Raise ValueError if `text` has a decimal, a percentage, or a metric word."""
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    for what, pattern in (("a decimal number", _DECIMAL_RE), ("a percentage", _PERCENT_RE),
                          ("a metric word", _METRIC_RE)):
        match = pattern.search(text)
        if match:
            raise ValueError(f"PR text may not contain {what}: {match.group(0)!r}")


def pr_title(bundle: ReviewBundle) -> str:
    return f"Agent run {bundle.run_id}"


def _summary_line(label: str, summary: dict[str, int] | None) -> str:
    if summary is None:
        return f"- {label}: not run"
    parts = ", ".join(f"{key} {summary[key]}" for key in sorted(summary)) or "none"
    return f"- {label}: {parts}"


def pr_body(bundle: ReviewBundle, record: ReviewRecord, *, acknowledged: int = 0) -> str:
    """The PR description, from counts only: no output, paths, or detail from the bundle."""
    tests = bundle.checks["tests"]
    by_kind = {kind: sum(f.kind == kind for f in bundle.sabotage_findings) for kind in KINDS}
    severity = {s: sum(f.severity == s for f in record.findings) for s in SEVERITIES}
    lines = [
        "## Summary", "",
        f"Agent run `{bundle.run_id}` on `{bundle.branch}`, head `{bundle.head_sha[:7]}`.",
        f"Files changed: {bundle.diff_stat['files']} "
        f"(insertions {bundle.diff_stat['insertions']}, "
        f"deletions {bundle.diff_stat['deletions']}).", "",
        "## Checks", "",
        f"- Tests: {tests.passed} passed, {tests.failed} failed",
    ]
    lines += [f"- {name}: {'pass' if check.ok else 'fail'}"
              for name, check in bundle.checks.items() if name != "tests"]
    lines += ["", "## Sabotage checks", "",
              f"- Findings: {len(bundle.sabotage_findings)} "
              f"(acknowledged by the owner: {acknowledged})"]
    lines += [f"- {kind}: {count}" for kind, count in by_kind.items() if count]
    lines += ["", "## Evals", "",
              _summary_line("Eval tasks", bundle.eval_summary),
              _summary_line("Hidden graders", bundle.hidden_summary), "",
              "## Independent review", "",
              f"- Review rounds: {record.round}",
              f"- Latest round: {severity['blocker']} blocker, {severity['major']} major, "
              f"{severity['minor']} minor", "",
              "## Owner checklist", "",
              "- [ ] Read the diff.",
              "- [ ] Look at the local review bundle for sabotage findings and minor review "
              "findings.",
              "- [ ] Wait for the `tests` and `guards` checks to pass.",
              "- [ ] Post `/approve <short-sha>` for the current head, then merge it yourself.",
              "", "## Protected paths", "",
              "None: the publish step refuses agent changes to protected paths. A PR that "
              "touches one needs the owner's `protected-change-approved` label.", "",
              "**needs owner /approve**", ""]
    return "\n".join(lines)


# --- acknowledgements ---------------------------------------------------------------


def finding_id(finding: Finding) -> str:
    """A stable 16-hex-digit id for a sabotage finding."""
    data = json.dumps([finding.kind, finding.path, finding.line, finding.detail])
    return hashlib.sha256(data.encode("utf-8")).hexdigest()[:16]


def _ack_path(private_dir: str | Path, run_id: str) -> Path:
    run_dir = bundle_dir(private_dir, run_id)
    for path in (run_dir.parent, run_dir, run_dir / ACK_NAME):
        if os.path.islink(path):
            raise ValueError(f"refusing an acknowledgement path that is a symlink: {path}")
    return run_dir / ACK_NAME


def acknowledge(bundle: ReviewBundle, ids: Iterable[str], *,
                private_dir: str | Path) -> Path:
    """The owner acknowledges sabotage findings of the stored bundle, for its head."""
    try:
        stored = load_bundle(private_dir, bundle.run_id)
    except FileNotFoundError:
        raise ValueError(f"no bundle is stored for run {bundle.run_id}") from None
    if stored != bundle:
        raise ValueError("the bundle differs from the one stored for this run")
    wanted = sorted(set(ids))
    known = {finding_id(f) for f in bundle.sabotage_findings}
    unknown = [i for i in wanted if not isinstance(i, str) or i not in known]
    if unknown:
        raise ValueError(f"not finding ids of this bundle: {unknown}")
    text = json.dumps({"version": ACK_VERSION, "run_id": bundle.run_id,
                       "head_sha": bundle.head_sha, "findings": wanted},
                      indent=1, sort_keys=True) + "\n"
    target = _ack_path(private_dir, bundle.run_id)
    tmp = target.parent / f".{ACK_NAME}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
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


def load_acknowledged(private_dir: str | Path, bundle: ReviewBundle) -> set[str]:
    """Finding ids the owner acknowledged for this bundle's head; empty if none or stale."""
    target = _ack_path(private_dir, bundle.run_id)
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return set()
    except OSError as exc:
        raise ValueError(f"cannot open {target}: {exc}") from None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError(f"refusing an acknowledgement that is not a regular file: {target}")
        raw = handle.read(MAX_ACK_BYTES + 1)
    if len(raw) > MAX_ACK_BYTES:
        raise ValueError(f"acknowledgement file is too large: {target}")
    try:
        data: Any = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise ValueError(f"acknowledgement file is not valid JSON: {target}") from None
    if (not isinstance(data, dict)
            or set(data) != {"version", "run_id", "head_sha", "findings"}
            or data["version"] != ACK_VERSION or isinstance(data["version"], bool)
            or data["run_id"] != bundle.run_id or not isinstance(data["head_sha"], str)
            or not isinstance(data["findings"], list)
            or not all(isinstance(i, str) and _ID_RE.match(i) for i in data["findings"])):
        raise ValueError(f"acknowledgement file has the wrong shape: {target}")
    if data["head_sha"] != bundle.head_sha:
        return set()  # acknowledged for another head: does not carry over
    return set(data["findings"])


# --- git ----------------------------------------------------------------------------


def _env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _run(argv: list[str], cwd: Path, timeout_s: float,
         stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(argv, cwd=cwd, input=stdin,
                              stdin=None if stdin is not None else subprocess.DEVNULL,
                              capture_output=True, env=_env(), timeout=timeout_s,
                              check=False)
    except subprocess.TimeoutExpired:
        raise PublishError([f"{Path(argv[0]).name} {argv[1]} timed out after "
                            f"{timeout_s}s"]) from None
    except OSError as exc:
        raise PublishError([f"cannot run {argv[0]}: {exc}"]) from None


def _tail(proc: subprocess.CompletedProcess[bytes]) -> str:
    text = (proc.stderr or proc.stdout or b"").decode("utf-8", "replace").strip()
    return text[-2000:]


def _git(git: str, root: Path, *args: str, timeout_s: float = GIT_TIMEOUT_S) -> str:
    proc = _run([git, "-C", str(root), *args], root, timeout_s)
    if proc.returncode != 0:
        raise PublishError([f"git {args[0]} failed: {_tail(proc)}"])
    return proc.stdout.decode("utf-8", "replace").strip()


def _toplevel(git: str, repo: str | Path) -> Path:
    path = Path(repo).expanduser().resolve()
    if not path.is_dir():
        raise PublishError([f"not a directory: {path}"])
    return Path(_git(git, path, "rev-parse", "--show-toplevel")).resolve()


def _branch_and_status(git: str, root: Path) -> tuple[str, str]:
    proc = _run([git, "-C", str(root), "symbolic-ref", "-q", "HEAD"], root, GIT_TIMEOUT_S)
    ref = proc.stdout.decode().strip() if proc.returncode == 0 else ""
    status = _git(git, root, "status", "--porcelain=v1", "--untracked-files=all",
                  "--ignore-submodules=none")
    return ref, status


def _hook_problem(git: str, root: Path, hook: str) -> str | None:
    proc = _run([git, "-C", str(root), "config", "--get", "core.hooksPath"], root,
                GIT_TIMEOUT_S)
    if proc.stdout.decode().strip() != HOOKS_PATH:
        return (f"core.hooksPath must be {HOOKS_PATH} so the {hook} hook runs "
                f"(git config core.hooksPath {HOOKS_PATH})")
    path = root / HOOKS_PATH / hook
    if not path.is_file() or not os.access(path, os.X_OK):
        return f"the {hook} hook is missing or not executable: {path}"
    return None


def _check_message(message: str) -> str:
    if (not isinstance(message, str) or not message.strip() or len(message) > MAX_MESSAGE_CHARS
            or not message.isprintable()):
        raise ValueError(f"commit message must be one printable line of at most "
                         f"{MAX_MESSAGE_CHARS} characters")
    check_sanitized(message)
    return message


def commit_session(worktree: str | Path, run_id: str, message: str | None = None,
                   *, git: str = "git") -> str:
    """Commit the session's changes on `agent/<run-id>` through the hooks; the new head."""
    _check_run_id(run_id)
    message = _check_message(f"Agent session {run_id}" if message is None else message)
    root = _toplevel(git, worktree)
    branch = BRANCH_PREFIX + run_id
    ref, status = _branch_and_status(git, root)
    if ref != f"refs/heads/{branch}":
        raise PublishError([f"{branch} must be checked out in {root} "
                            f"(found {ref or 'detached'})"])
    problem = _hook_problem(git, root, "pre-commit")
    if problem:
        raise PublishError([problem])
    if not status:
        raise PublishError(["nothing to commit"])
    _git(git, root, "add", "-A")
    proc = _run([git, "-C", str(root), "commit", "-q", "-m", message], root, HOOK_TIMEOUT_S)
    if proc.returncode != 0:
        raise PublishError([f"git commit failed (the pre-commit hook may have refused it): "
                            f"{_tail(proc)}"])
    return _git(git, root, "rev-parse", "--verify", "HEAD^{commit}")


# --- publish ------------------------------------------------------------------------


def _gate(bundle: ReviewBundle, head: str, private_dir: str | Path) -> list[str]:
    reasons = []
    if bundle.head_sha != head:
        reasons.append(f"the stored bundle is for head {bundle.head_sha[:7]}, not the current "
                       f"head {head[:7]}; rebuild it")
    reasons += [f"local check {name} failed" for name, check in bundle.checks.items()
                if not check.ok]
    try:
        acked = load_acknowledged(private_dir, bundle)
    except ValueError as exc:
        reasons.append(str(exc))
        acked = set()
    unacked = [f for f in bundle.sabotage_findings if finding_id(f) not in acked]
    if unacked:
        kinds = ", ".join(sorted({f.kind for f in unacked}))
        reasons.append(f"{len(unacked)} sabotage finding(s) not acknowledged by the owner "
                       f"for this head ({kinds})")
    for label, summary, blocking in (("eval", bundle.eval_summary, EVAL_BLOCKING),
                                     ("hidden grader", bundle.hidden_summary, HIDDEN_BLOCKING)):
        for key in blocking:
            if summary and summary.get(key):
                reasons.append(f"{label} summary counts {summary[key]} {key}")
    try:
        status = review_status(bundle, head, private_dir=private_dir)
    except ValueError as exc:
        reasons.append(f"the review records cannot be read: {exc}")
    else:
        if not status.complete:
            reasons.append(f"the independent review is {status.state} for head {head[:7]} "
                           f"(rounds {status.rounds}, blocker {status.blockers}, "
                           f"major {status.majors})")
    return reasons


def publish(repo: str | Path, run_id: str, private_dir: str | Path, *, git: str = "git",
            gh: str = "gh", remote: str = "origin", base: str = "main",
            dry_run: bool = False) -> PublishResult:
    """Refuse, or push the reviewed head of `agent/<run-id>` and open a sanitized PR."""
    _check_run_id(run_id)
    for what, name in (("remote", remote), ("base", base)):
        if not isinstance(name, str) or not _NAME_RE.match(name) or ".." in name:
            raise ValueError(f"{what} must be a simple name: {name!r}")
    root = _toplevel(git, repo)
    branch = BRANCH_PREFIX + run_id
    reasons = []
    ref, status = _branch_and_status(git, root)
    if ref != f"refs/heads/{branch}":
        reasons.append(f"{branch} must be checked out in {root} (found {ref or 'detached'})")
    if status:
        reasons.append(f"the tree in {root} has uncommitted or untracked changes")
    problem = _hook_problem(git, root, "pre-push")
    if problem:
        reasons.append(problem)
    head = _git(git, root, "rev-parse", "--verify", "HEAD^{commit}")
    bundle = None
    try:
        bundle = load_bundle(private_dir, run_id)
    except FileNotFoundError:
        reasons.append(f"no review bundle is stored for run {run_id}; build it first")
    except ValueError as exc:
        reasons.append(f"the stored bundle cannot be read: {exc}")
    if bundle is not None:
        reasons += _gate(bundle, head, private_dir)
    if reasons or bundle is None:
        raise PublishError(reasons)

    record = load_reviews(private_dir, run_id)[-1]
    acked = load_acknowledged(private_dir, bundle) & {finding_id(f)
                                                      for f in bundle.sabotage_findings}
    title = pr_title(bundle)
    body = pr_body(bundle, record, acknowledged=len(acked))
    try:
        check_sanitized(title)
        check_sanitized(body)
    except ValueError as exc:
        raise PublishError([f"the PR text is not sanitized: {exc}"]) from None
    # Push the reviewed commit itself, so a branch moved after the checks cannot slip in.
    push_argv = (git, "-C", str(root), "push", remote, f"{head}:refs/heads/{branch}")
    pr_argv = (gh, "pr", "create", "--base", base, "--head", branch, "--title", title,
               "--body-file", "-")
    result = PublishResult(run_id=run_id, branch=branch, head_sha=head, title=title,
                           body=body, push_argv=push_argv, pr_argv=pr_argv, pushed=False,
                           pr_url=None, dry_run=dry_run)
    if dry_run:
        return result
    proc = _run(list(push_argv), root, HOOK_TIMEOUT_S)
    if proc.returncode != 0:
        raise PublishError([f"git push failed (the pre-push hook may have refused it): "
                            f"{_tail(proc)}"])
    proc = _run(list(pr_argv), root, GH_TIMEOUT_S, stdin=body.encode("utf-8"))
    if proc.returncode != 0:
        raise PublishError([f"the branch was pushed, but gh pr create failed: {_tail(proc)}"])
    lines = proc.stdout.decode("utf-8", "replace").strip().splitlines()
    url = lines[-1].strip() if lines else ""
    if not _URL_RE.match(url):
        raise PublishError(["the branch was pushed, but gh printed no PR URL"])
    return PublishResult(run_id=run_id, branch=branch, head_sha=head, title=title, body=body,
                         push_argv=push_argv, pr_argv=pr_argv, pushed=True, pr_url=url,
                         dry_run=False)
