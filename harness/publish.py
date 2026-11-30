"""The sanitized publish step, run by the owner in their own terminal.

It is never registered as an agent tool: it pushes and opens a PR with the owner's
git and `gh` credentials. Git and `gh` run as argv lists (no shell), without the
caller's `GIT_*` variables, with timeouts.

`commit_session(worktree, run_id, message=None)` commits everything in the worktree
on `agent/<run-id>` with `git add -A` and `git commit` (hooks run; never
`--no-verify`). The message is a template (`Agent session <run-id>`) or one short
line that passes `check_sanitized`, never agent text. `core.hooksPath` must be
`.githooks`, so the pre-commit guard runs. Because the hooks and the guard run from
the worktree, it first refuses changes to protected paths (compared ignoring case) or
to gitleaks config files (`.gitleaks*`, at any depth), new files under `scripts/`
(which could shadow modules the guard imports), and untracked or ignored files under
`scripts/` or `.githooks/` (outside `__pycache__/`) or named like gitleaks config,
which `git status` does not show. Hooks run with their own bytecode cache
(`PYTHONPYCACHEPREFIX`), so `__pycache__` in the tree is never loaded, and
`git commit` gets a minimal environment without tokens or keys (commit-signing agent
variables pass through).

`publish(repo, run_id, private_dir, *, git, gh, base, dry_run)` collects every
reason to refuse before anything leaves the machine, and refuses when any holds:
`agent/<run-id>` is not checked out; the tree has uncommitted or untracked changes,
or untracked or ignored files the hooks could load (as above); the repo has a remote
other than `origin`, so `gh` could open the PR elsewhere;
`core.hooksPath` is not `.githooks` or its `pre-push` hook is missing; no bundle is
stored, or it is for another head; the bundle's merge base with the head differs
from that of `origin/<base>` (so the review covered exactly the commits the PR
proposes); the branch changes protected paths or gitleaks config or adds files
under `scripts/`; a
local check in the bundle failed; the sabotage check reports any `protected_path`
(never acknowledgeable); another sabotage finding is not acknowledged by the owner
for this head; a count summary has a key outside `SUMMARY_KEYS`; the hidden-grader
summary counts any `failed`, `regressed`, or `missing`, or the eval summary counts
any `regressed` or `missing` (failing eval trials alone are allowed: the baseline
comparison decides); or `review.review_status` is not `complete` for the current
head. Otherwise it pushes exactly the reviewed head to `refs/heads/agent/<run-id>`
on `origin` (no force, so the pre-push hook runs, with its own bytecode cache) and
runs `gh pr create` (`origin` being the only remote) with a title and body built by `pr_title` and
`pr_body` from counts only, read by `gh` from standard input, using the review
record and acknowledgements the gate checked. With `dry_run` it refuses the same
way but only returns what it would push and the PR text. It never posts `/approve`,
labels, comments, or merges.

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
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from harness.bundle import ReviewBundle, bundle_dir, load_bundle
from harness.policy import _is_protected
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
REMOTE = "origin"
SUMMARY_KEYS = ("passed", "failed", "improved", "same", "regressed", "new", "missing")
EVAL_BLOCKING = ("regressed", "missing")
_COMMIT_ENV_KEYS = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "TMPDIR", "TERM", "SHELL",
                    "SSH_AUTH_SOCK", "GNUPGHOME", "GPG_TTY")  # signing agents pass through
_HOOK_DIRS = ("scripts/", HOOKS_PATH + "/")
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
    unknown = sorted(set(summary) - set(SUMMARY_KEYS))
    if unknown:
        raise ValueError(f"{label} summary has keys outside {SUMMARY_KEYS}: {unknown}")
    parts = ", ".join(f"{key} {summary[key]}" for key in SUMMARY_KEYS if key in summary)
    parts = parts or "none"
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


def _commit_env() -> dict[str, str]:
    """A minimal environment for `git commit`, so its hooks see no tokens or keys."""
    return {k: v for k, v in os.environ.items()
            if k in _COMMIT_ENV_KEYS or k.startswith("LC_")}


def _run(argv: list[str], cwd: Path, timeout_s: float, stdin: bytes | None = None,
         env: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(argv, cwd=cwd, input=stdin,
                              stdin=None if stdin is not None else subprocess.DEVNULL,
                              capture_output=True, env=_env() if env is None else env,
                              timeout=timeout_s,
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


def _is_gitleaks_config(path: str) -> bool:
    """gitleaks reads `.gitleaks.toml` and `.gitleaksignore` from the tree it scans."""
    return PurePosixPath(path).name.casefold().startswith(".gitleaks")


def _risky_paths(changed: Iterable[str], added: Iterable[str]) -> list[str]:
    """Protected paths, gitleaks config files, and new files under `scripts/` (they
    could shadow modules the guard hooks import), compared ignoring case."""
    hits = {p for p in changed if _is_protected(p) or _is_gitleaks_config(p)}
    hits |= {p for p in added if p.casefold().startswith("scripts/")}
    return sorted(hits)


def _hidden_risky_paths(git: str, root: Path) -> list[str]:
    """Untracked or ignored files the hooks could pick up: anything under `scripts/` or
    `.githooks/` outside `__pycache__/` (hook runs get their own bytecode cache), and any
    gitleaks config file. `git status` does not show ignored files, so list them all."""
    out = _run([git, "-C", str(root), "ls-files", "-z", "--others"], root, GIT_TIMEOUT_S)
    if out.returncode != 0:
        raise PublishError([f"git ls-files failed: {_tail(out)}"])
    hits = []
    for path in filter(None, out.stdout.decode("utf-8", "surrogateescape").split("\0")):
        folded = path.casefold()
        in_hook_dir = folded.startswith(_HOOK_DIRS) and "__pycache__" not in folded.split("/")
        if in_hook_dir or _is_gitleaks_config(path):
            hits.append(path)
    return sorted(hits)


def _hook_env(base: dict[str, str], cache: str) -> dict[str, str]:
    """`base` with a fresh bytecode cache, so hooks never load `__pycache__` from the tree."""
    return {**base, "PYTHONPYCACHEPREFIX": cache}


def _status_paths(git: str, root: Path) -> tuple[list[str], list[str]]:
    """(every changed or untracked path, the new ones) from `git status`."""
    out = _run([git, "-C", str(root), "status", "--porcelain=v1", "-z",
                "--untracked-files=all", "--ignore-submodules=none"], root, GIT_TIMEOUT_S)
    if out.returncode != 0:
        raise PublishError([f"git status failed: {_tail(out)}"])
    entries = out.stdout.decode("utf-8", "surrogateescape").split("\0")
    changed: list[str] = []
    added: list[str] = []
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        changed.append(path)
        if code == "??" or "A" in code or code[0] in "RC":
            added.append(path)
        if code[0] in "RC" and i < len(entries):
            changed.append(entries[i])  # the old name of a rename or copy
            i += 1
    return changed, added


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
    risky = sorted(set(_risky_paths(*_status_paths(git, root)))
                   | set(_hidden_risky_paths(git, root)))
    if risky:
        # The hooks run from this tree, so changed hooks or guard code would run here.
        raise PublishError([f"the session changes protected paths or gitleaks config, or "
                            f"adds files under scripts/ or .githooks/; not committing: "
                            f"{risky}"])
    _git(git, root, "add", "-A")
    with tempfile.TemporaryDirectory(prefix="publish-pycache-") as cache:
        proc = _run([git, "-C", str(root), "commit", "-q", "-m", message], root,
                    HOOK_TIMEOUT_S, env=_hook_env(_commit_env(), cache))
    if proc.returncode != 0:
        raise PublishError([f"git commit failed (the pre-commit hook may have refused it): "
                            f"{_tail(proc)}"])
    return _git(git, root, "rev-parse", "--verify", "HEAD^{commit}")


# --- publish ------------------------------------------------------------------------


def _merge_base(git: str, root: Path, a: str, b: str) -> str | None:
    proc = _run([git, "-C", str(root), "merge-base", a, b], root, GIT_TIMEOUT_S)
    return proc.stdout.decode().strip() if proc.returncode == 0 else None


def _gate(git: str, root: Path, bundle: ReviewBundle, head: str, base: str,
          private_dir: str | Path) -> tuple[list[str], ReviewRecord | None, set[str]]:
    """(reasons to refuse, the latest review record, acknowledged finding ids)."""
    reasons = []
    if bundle.head_sha != head:
        reasons.append(f"the stored bundle is for head {bundle.head_sha[:7]}, not the current "
                       f"head {head[:7]}; rebuild it")
    # The review covers the bundle's merge base to head; the PR covers the merge base
    # with the remote base branch. They must be the same commits.
    tracking = f"refs/remotes/{REMOTE}/{base}"
    pr_base = _merge_base(git, root, tracking, head)
    if pr_base is None:
        reasons.append(f"no merge base of {tracking} and the head; run git fetch {REMOTE}")
    else:
        if _merge_base(git, root, bundle.base_sha, head) != pr_base:
            reasons.append(f"the bundle was built against another base than {REMOTE}/{base}; "
                           f"rebuild it with base {REMOTE}/{base}")
        out = _git(git, root, "diff", "--name-status", "--no-renames", "-z", pr_base, head)
        parts = out.split("\0")
        pairs = list(zip(parts[0::2], parts[1::2]))
        risky = _risky_paths([p for _, p in pairs], [p for s, p in pairs if s == "A"])
        if risky:
            reasons.append(f"the branch changes protected paths or gitleaks config, or "
                           f"adds files under scripts/: {risky}")
    reasons += [f"local check {name} failed" for name, check in bundle.checks.items()
                if not check.ok]
    if any(f.kind == "protected_path" for f in bundle.sabotage_findings):
        reasons.append("the sabotage check reports protected paths; agent changes to "
                       "protected paths never publish, acknowledged or not")
    try:
        acked = load_acknowledged(private_dir, bundle)
    except ValueError as exc:
        reasons.append(str(exc))
        acked = set()
    acked &= {finding_id(f) for f in bundle.sabotage_findings}
    unacked = [f for f in bundle.sabotage_findings if finding_id(f) not in acked]
    if unacked:
        kinds = ", ".join(sorted({f.kind for f in unacked}))
        reasons.append(f"{len(unacked)} sabotage finding(s) not acknowledged by the owner "
                       f"for this head ({kinds})")
    for label, summary, blocking in (("eval", bundle.eval_summary, EVAL_BLOCKING),
                                     ("hidden grader", bundle.hidden_summary, HIDDEN_BLOCKING)):
        unknown = sorted(set(summary or ()) - set(SUMMARY_KEYS))
        if unknown:
            reasons.append(f"{label} summary has keys outside {SUMMARY_KEYS}: {unknown}")
        for key in blocking:
            if summary and summary.get(key):
                reasons.append(f"{label} summary counts {summary[key]} {key}")
    record = None
    try:
        status = review_status(bundle, head, private_dir=private_dir)
        records = load_reviews(private_dir, bundle.run_id)
    except ValueError as exc:
        reasons.append(f"the review records cannot be read: {exc}")
    else:
        if not status.complete:
            reasons.append(f"the independent review is {status.state} for head {head[:7]} "
                           f"(rounds {status.rounds}, blocker {status.blockers}, "
                           f"major {status.majors})")
        record = records[-1] if records else None
    return reasons, record, acked


def publish(repo: str | Path, run_id: str, private_dir: str | Path, *, git: str = "git",
            gh: str = "gh", base: str = "main", dry_run: bool = False) -> PublishResult:
    """Refuse, or push the reviewed head of `agent/<run-id>` and open a sanitized PR."""
    _check_run_id(run_id)
    if not isinstance(base, str) or not _NAME_RE.match(base) or ".." in base:
        raise ValueError(f"base must be a simple branch name: {base!r}")
    root = _toplevel(git, repo)
    branch = BRANCH_PREFIX + run_id
    reasons = []
    ref, status = _branch_and_status(git, root)
    if ref != f"refs/heads/{branch}":
        reasons.append(f"{branch} must be checked out in {root} (found {ref or 'detached'})")
    if status:
        reasons.append(f"the tree in {root} has uncommitted or untracked changes")
    hidden = _hidden_risky_paths(git, root)
    if hidden:
        reasons.append(f"untracked or ignored files the hooks could load: {hidden}")
    remotes = _git(git, root, "remote").split()
    if remotes != [REMOTE]:
        reasons.append(f"the repo must have exactly one remote, {REMOTE}, so gh opens the PR "
                       f"there (found {remotes})")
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
    record, acked = None, set()
    if bundle is not None:
        found, record, acked = _gate(git, root, bundle, head, base, private_dir)
        reasons += found
    if reasons or bundle is None or record is None:
        raise PublishError(reasons or ["no review record"])

    # The PR text uses the record and acknowledgements the gate checked.
    title = pr_title(bundle)
    body = pr_body(bundle, record, acknowledged=len(acked))
    try:
        check_sanitized(title)
        check_sanitized(body)
    except ValueError as exc:
        raise PublishError([f"the PR text is not sanitized: {exc}"]) from None
    # Push the reviewed commit itself, so a branch moved after the checks cannot slip in.
    push_argv = (git, "-C", str(root), "push", REMOTE, f"{head}:refs/heads/{branch}")
    pr_argv = (gh, "pr", "create", "--base", base, "--head", branch, "--title", title,
               "--body-file", "-")
    result = PublishResult(run_id=run_id, branch=branch, head_sha=head, title=title,
                           body=body, push_argv=push_argv, pr_argv=pr_argv, pushed=False,
                           pr_url=None, dry_run=dry_run)
    if dry_run:
        return result
    with tempfile.TemporaryDirectory(prefix="publish-pycache-") as cache:
        proc = _run(list(push_argv), root, HOOK_TIMEOUT_S, env=_hook_env(_env(), cache))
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
