"""The session system prompt: repo rules, the task, and the methods already tried.

`build_system_prompt(repo_root, private_dir, task)` returns, in this order:
1. the text of `AGENTS.md` at `repo_root` (required; a missing file raises);
2. the task;
3. `notes/METHODS.md` from the private directory, when `private_dir` is given and the
   file exists, so the agent does not repeat methods already tried.

The notes are read into the returned string only. Nothing is written anywhere.

The prompt is cut to `max_chars`. Rules and task come first, so the methods notes
are cut before them. A cut prompt ends with the marker
`[truncated: prompt cut to N chars]` and is exactly `max_chars` long. The notes file
is read only up to what could fit, so a huge file is never read whole.

The private directory must be outside any git working tree (checked with
`harness.trace.ensure_outside_git_repo`, which also refuses a symlinked directory).
A symlinked `notes/` directory or `METHODS.md`, or a `METHODS.md` that is not a
regular file, is refused with ValueError rather than followed.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from harness.trace import ensure_outside_git_repo

DEFAULT_MAX_CHARS = 60_000
MIN_MAX_CHARS = 100
METHODS_PATH = ("notes", "METHODS.md")
_MARKER = "\n[truncated: prompt cut to {n} chars]"


def build_system_prompt(repo_root: str | Path, private_dir: str | Path | None, task: str,
                        *, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    if not isinstance(task, str):
        raise TypeError("task must be a string")
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise TypeError("max_chars must be an int")
    if max_chars < MIN_MAX_CHARS:
        raise ValueError(f"max_chars must be at least {MIN_MAX_CHARS}")

    rules = (Path(repo_root) / "AGENTS.md").read_text(encoding="utf-8")
    parts = ["# Repository rules (AGENTS.md)\n\n" + rules.rstrip("\n"),
             "# Task\n\n" + task]
    if private_dir is not None:
        methods = _read_methods(Path(private_dir), limit=max_chars + 1)
        if methods is not None:
            parts.append("# Methods already tried (notes/METHODS.md)\n\n"
                         + methods.rstrip("\n"))
    prompt = "\n\n".join(parts) + "\n"
    if len(prompt) <= max_chars:
        return prompt
    marker = _MARKER.format(n=max_chars)
    return prompt[:max_chars - len(marker)] + marker


def _read_methods(private_dir: Path, *, limit: int) -> str | None:
    """Up to `limit` chars of notes/METHODS.md, or None when it does not exist."""
    root = ensure_outside_git_repo(private_dir)
    notes = root / METHODS_PATH[0]
    if os.path.islink(notes):
        raise ValueError(f"refusing a symlinked notes directory: {notes}")
    path = notes / METHODS_PATH[1]
    if not os.path.lexists(path):
        return None
    if os.path.islink(path):
        raise ValueError(f"refusing a symlinked methods file: {path}")
    # O_NOFOLLOW closes the gap between the check above and the open.
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"methods file is not a regular file: {path}")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            data = fh.read(limit * 4)  # a UTF-8 char is at most 4 bytes
    finally:
        os.close(fd)
    return data.decode("utf-8", errors="replace")[:limit]
