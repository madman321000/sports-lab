"""The private directory: its layout, the refusal of any path inside a git working
tree, and run ids. Everything research writes goes under `$SPORTS_LAB_PRIVATE_DIR`
through these helpers."""

from __future__ import annotations

import os
import re
import secrets
import stat
from datetime import datetime, timezone
from pathlib import Path

PRIVATE_LAYOUT = ("data", "models", "notes", "notes/analysis", "evals")
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")

_REPO_ROOT = Path(__file__).resolve().parent.parent


def ensure_outside_git_repo(path: str | Path) -> Path:
    """Return the resolved path, or raise ValueError if it is inside a git working tree."""
    given = Path(path).expanduser()
    if os.path.islink(given):
        raise ValueError(f"refusing a path that is a symlink: {given}")
    resolved = given.resolve()
    if resolved == _REPO_ROOT or _REPO_ROOT in resolved.parents:
        raise ValueError(f"refusing a path inside this repository: {resolved}")
    for directory in (resolved, *resolved.parents):
        if os.path.lexists(directory / ".git"):
            raise ValueError(f"refusing a path inside a git working tree ({directory}): "
                             f"{resolved}")
    return resolved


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
            os.chmod(parent, 0o700)
    for path in paths:
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"refusing a private directory entry that is not a directory: "
                             f"{path}")
        os.chmod(path, 0o700)
    return resolved


def new_run_id() -> str:
    """Return a new unique run id: UTC timestamp plus 8 random hex digits."""
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{now}-{secrets.token_hex(4)}"
