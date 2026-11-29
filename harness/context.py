"""The session system prompt: repo rules, the task, and the methods already tried.

`build_system_prompt(repo_root, private_dir, task)` returns, in this order:
1. the text of `AGENTS.md` at `repo_root` (required; a missing file raises);
2. the task;
3. `notes/METHODS.md` from the private directory, when `private_dir` is given and the
   file exists, so the agent does not repeat methods already tried.

The notes are read into the returned string only. Nothing is written anywhere.

The prompt is cut to `max_chars`, keeping its leading part: the methods notes are
cut first, and the task or rules only when they alone exceed the limit minus the
marker's length (about 40 chars). An empty or whitespace-only notes file adds no
section. Supported on macOS and Linux (it needs `O_DIRECTORY` and `dir_fd`). Whenever any
content is left out, the prompt ends with the marker
`[truncated: prompt cut to N chars]` and is exactly `max_chars` long. The notes file
is read only up to what could fit, so a huge file is never read whole.

The private directory must be outside any git working tree (checked with
`harness.trace.ensure_outside_git_repo`, which also refuses a symlinked directory).
A symlinked `notes/` directory or `METHODS.md`, a `notes` that is not a directory,
or a `METHODS.md` that is not a regular file (a FIFO is opened non-blocking, so it
cannot hang the read) is refused with ValueError rather than followed. Other open
or read failures raise OSError.
"""

from __future__ import annotations

import errno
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
        if methods is not None and (methods[1] or methods[0].strip()):
            text, cut = methods
            # A cut read keeps its trailing text, so the prompt stays over the limit
            # and is marked; only a complete file is trimmed.
            parts.append("# Methods already tried (notes/METHODS.md)\n\n"
                         + (text if cut else text.rstrip("\n")))
    prompt = "\n\n".join(parts) + "\n"
    if len(prompt) <= max_chars:
        return prompt
    marker = _MARKER.format(n=max_chars)
    return prompt[:max_chars - len(marker)] + marker


def _read_methods(private_dir: Path, *, limit: int) -> tuple[str, bool] | None:
    """(text, cut): up to `limit` chars of notes/METHODS.md, and whether the read
    stopped before the end of the file. None when the notes or the file do not exist.

    `notes/` and `METHODS.md` are each opened with O_NOFOLLOW, the file relative to the
    open directory, so a symlink swapped in after the private-dir check is not followed.
    """
    root = ensure_outside_git_repo(private_dir)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    notes_fd = _open_or_none(root / METHODS_PATH[0],
                             os.O_RDONLY | os.O_DIRECTORY | nofollow, None, "notes directory",
                             root / METHODS_PATH[0])
    if notes_fd is None:
        return None
    try:
        fd = _open_or_none(METHODS_PATH[1], os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0),
                           notes_fd, "methods file", root / Path(*METHODS_PATH))
    finally:
        os.close(notes_fd)
    if fd is None:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"methods file is not a regular file: {root / Path(*METHODS_PATH)}")
        max_bytes = limit * 4  # a UTF-8 char is at most 4 bytes
        chunks: list[bytes] = []
        total = 0
        while total < max_bytes:
            chunk = os.read(fd, min(65_536, max_bytes - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        more = info.st_size > total  # the file goes on past what was read
    finally:
        os.close(fd)
    text = b"".join(chunks).decode("utf-8", errors="replace")
    return text[:limit], more or len(text) > limit


def _open_or_none(path: str | Path, flags: int, dir_fd: int | None, what: str,
                  shown: Path) -> int | None:
    """Open, returning None if it does not exist and ValueError for a symlink or wrong type."""
    try:
        return os.open(path, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK):
            raise ValueError(f"refusing {what} (a symlink or not the expected type): "
                             f"{shown}") from None
        raise
