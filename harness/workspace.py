"""The private directory layout, run ids, and one git worktree per agent session.

`ensure_private_layout(root)` creates the private directory and its `data/`,
`models/`, `traces/`, `notes/`, `notes/analysis/`, `evals/`, `graders/`, and
`reviews/` subdirectories with mode 0700,
and returns the resolved root. The root must be outside any git working tree, and
neither it nor a layout entry may be a symlink or a non-directory; everything is
checked before anything is created. Existing directories keep their content and are
set to mode 0700.

`new_run_id()` returns a unique id such as `20261129T183000Z-1a2b3c4d` (UTC time plus
random hex), valid for traces, the ledger, and a branch name.

`create_session_worktree(repo, run_id, base="main", *, root=None)` creates branch
`agent/<run-id>` at `base` and checks it out, with git hooks off, in a new worktree at
`<root>/<run-id>`, where `root` defaults to `<repo-name>-worktrees/` beside the
repository. The worktree must be outside any git working tree, and the branch and
path must not exist yet.
`remove_session_worktree(repo, run_id)` removes that worktree and keeps the branch
for review. It refuses a worktree with uncommitted or untracked changes, and a branch
checked out in the main worktree. Gitignored files in the worktree (caches, build
output) are deleted with it, like `git worktree remove`.

Git runs as an argv list with no shell, a timeout, and `GIT_*` variables removed from
its environment, so a caller's `GIT_DIR` cannot point it at another repository. This
is the harness running git; agents never run git themselves (see policy.py).
"""

from __future__ import annotations

import os
import re
import secrets
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from harness.trace import ensure_outside_git_repo

PRIVATE_LAYOUT = ("data", "models", "traces", "notes", "notes/analysis", "evals", "graders",
                  "reviews")
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
BRANCH_PREFIX = "agent/"
GIT_TIMEOUT_S = 60


class WorkspaceError(RuntimeError):
    """A git operation for a session worktree failed or was refused."""


def ensure_private_layout(root: str | Path) -> Path:
    """Create the private directory layout under `root` and return the resolved root."""
    resolved = ensure_outside_git_repo(root)
    paths = [resolved, *(resolved / sub for sub in PRIVATE_LAYOUT)]
    for path in paths:
        if os.path.islink(path):
            raise ValueError(f"refusing a private directory entry that is a symlink: {path}")
        if os.path.lexists(path) and not path.is_dir():
            raise ValueError(f"refusing a private directory entry that is not a directory: "
                             f"{path}")
    for parent in reversed(resolved.parents):
        if not parent.exists():
            os.mkdir(parent, 0o700)
            os.chmod(parent, 0o700)  # mkdir's mode is reduced by the umask
    for path in paths:
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"refusing a private directory entry that is not a directory: "
                             f"{path}")
        os.chmod(path, 0o700)  # checked above to be a real directory, not a symlink
    return resolved


def new_run_id() -> str:
    """Return a new unique run id: UTC timestamp plus 8 random hex digits."""
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{now}-{secrets.token_hex(4)}"


def _check_run_id(run_id: object) -> str:
    if not isinstance(run_id, str):
        raise TypeError("run_id must be a string")
    if not RUN_ID_RE.match(run_id):
        raise ValueError(f"run_id must match {RUN_ID_RE.pattern}")
    return run_id


def _git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                              text=True, env=env, timeout=GIT_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired as exc:
        raise WorkspaceError(f"git {args[0]} timed out after {GIT_TIMEOUT_S}s") from exc
    if proc.returncode != 0:
        raise WorkspaceError(f"git {args[0]} failed: {proc.stderr.strip()}")
    return proc.stdout


def _toplevel(repo: str | Path) -> Path:
    path = Path(repo).expanduser().resolve()
    if not path.is_dir():
        raise WorkspaceError(f"not a directory: {path}")
    return Path(_git(path, "rev-parse", "--show-toplevel").strip()).resolve()


def _branch_exists(repo: Path, branch: str) -> bool:
    try:
        _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    except WorkspaceError:
        return False
    return True


def create_session_worktree(repo: str | Path, run_id: str, base: str = "main", *,
                            root: str | Path | None = None) -> Path:
    """Create branch `agent/<run_id>` at `base` in a new worktree; return its path."""
    _check_run_id(run_id)
    if not isinstance(base, str) or not base or base.startswith("-"):
        raise ValueError("base must be a non-empty ref name that does not start with '-'")
    top = _toplevel(repo)
    try:
        commit = _git(top, "rev-parse", "--verify", "--quiet", "--end-of-options",
                      f"{base}^{{commit}}").strip()
    except WorkspaceError:
        raise WorkspaceError(f"base is not a commit: {base!r}") from None
    root_path = Path(root) if root is not None else top.parent / f"{top.name}-worktrees"
    path = ensure_outside_git_repo(Path(root_path).expanduser() / run_id)
    if os.path.lexists(path):
        raise WorkspaceError(f"worktree path already exists: {path}")
    branch = BRANCH_PREFIX + run_id
    if _branch_exists(top, branch):
        raise WorkspaceError(f"branch already exists: {branch}")
    # Default umask, not 0700: a worktree holds public repo code, not private material.
    path.parent.mkdir(parents=True, exist_ok=True)
    # No hooks: with a relative core.hooksPath, a post-checkout hook would come from
    # the checked-out base, which may hold agent-written code.
    _git(top, "-c", "core.hooksPath=/dev/null", "worktree", "add", "--quiet", "-b",
         branch, str(path), commit)
    return path


def _worktrees(repo: Path) -> list[dict[str, str]]:
    """Parse `git worktree list --porcelain -z`; the first entry is the main worktree."""
    entries: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for field in _git(repo, "worktree", "list", "--porcelain", "-z").split("\0"):
        if not field:
            if current:
                entries.append(current)
            current = {}
            continue
        key, _, value = field.partition(" ")
        current[key] = value
    if current:
        entries.append(current)
    return entries


def remove_session_worktree(repo: str | Path, run_id: str) -> Path:
    """Remove the worktree of branch `agent/<run_id>`, keep the branch; return its path."""
    _check_run_id(run_id)
    top = _toplevel(repo)
    ref = f"refs/heads/{BRANCH_PREFIX}{run_id}"
    entries = _worktrees(top)
    for index, entry in enumerate(entries):
        if entry.get("branch") != ref:
            continue
        if index == 0:
            raise WorkspaceError(f"{ref} is checked out in the main worktree; not removing it")
        path = Path(entry["worktree"]).resolve()
        _git(top, "worktree", "remove", str(path))
        return path
    raise WorkspaceError(f"no worktree has {ref} checked out")
