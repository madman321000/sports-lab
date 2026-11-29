"""JSONL run traces with secret redaction, and the refuse-inside-a-git-repo check.

`TraceWriter(path)` appends one JSON object per line:
`{"ts", "run_id", "step", "kind", "data"}`. `ts` is UTC ISO 8601. Each event is
flushed as soon as it is written. The file is created with mode 0600.

Before writing, `data` is copied into plain JSON values and redacted:
- strings matching the guard's secret patterns (imported from `scripts/guard.py`) are
  replaced with `REDACTED`;
- values under a key whose words include token, key, secret, password, or credential
  (`api_key`, `authToken`; not `input_tokens` or `monkey`) are replaced whole;
- the writer also replaces exact copies of values from environment variables named
  like secrets (`*_TOKEN`, `*_API_KEY`, ...), read when the writer is created.
Redaction is pattern-based and can miss things, so traces stay in the private
directory.

Traces and the ledger must live outside any git working tree, so they can never be
committed: `ensure_outside_git_repo(path)` refuses a path in or under a directory
that has a `.git` entry (a repository or a worktree), or inside this repository.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path, PurePath
from typing import Any, Callable, Iterable

REDACTED = "[REDACTED]"

_REPO_ROOT = Path(__file__).resolve().parent.parent
_GUARD = _REPO_ROOT / "scripts" / "guard.py"

# Words that mark a key (or environment variable name) as secret.
SECRET_KEY_WORDS = frozenset({"token", "key", "secret", "password", "passwd", "credential",
                              "credentials", "apikey", "accesstoken", "privatekey"})
_MIN_ENV_SECRET_LEN = 8
_MAX_DEPTH = 50


def _load_guard():
    mod = sys.modules.get("guard")
    if mod is not None and Path(getattr(mod, "__file__", "") or "").resolve() == _GUARD:
        return mod
    spec = importlib.util.spec_from_file_location("guard", _GUARD)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {_GUARD}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sys.modules.setdefault("guard", mod)
    return mod


SECRET_PATTERNS: tuple[re.Pattern[str], ...] = tuple(rx for _, rx in _load_guard().SECRET_PATTERNS)


def ensure_outside_git_repo(path: str | Path) -> Path:
    """Return the resolved path, or raise ValueError if it is inside a git working tree."""
    resolved = Path(path).expanduser().resolve()
    if resolved == _REPO_ROOT or _REPO_ROOT in resolved.parents:
        raise ValueError(f"refusing a path inside this repository: {resolved}")
    for directory in (resolved, *resolved.parents):
        if os.path.lexists(directory / ".git"):
            raise ValueError(f"refusing a path inside a git working tree ({directory}): "
                             f"{resolved}")
    return resolved


def _key_words(key: str) -> set[str]:
    return {w.lower() for w in re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])", key)}


def is_secret_key(key: str) -> bool:
    return bool(_key_words(key) & SECRET_KEY_WORDS)


def _redact_text(text: str, extra: tuple[str, ...]) -> str:
    for rx in SECRET_PATTERNS:
        text = rx.sub(REDACTED, text)
    for value in extra:
        text = text.replace(value, REDACTED)
    return text


def _plain(value: Any, extra: tuple[str, ...], depth: int) -> Any:
    if depth > _MAX_DEPTH:
        return "[too deep]"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, str):
        return _redact_text(value, extra)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        value = {f.name: getattr(value, f.name) for f in dataclasses.fields(value)}
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            key = _redact_text(str(k), extra)
            out[key] = REDACTED if is_secret_key(key) else _plain(v, extra, depth + 1)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(v, extra, depth + 1) for v in value]
    if isinstance(value, PurePath):
        return _redact_text(value.as_posix(), extra)
    return _redact_text(str(value), extra)


def redact(data: Any, extra_secrets: Iterable[str] = ()) -> Any:
    """A redacted copy of `data` made of plain JSON values. The input is not changed."""
    extra = tuple(sorted({s for s in extra_secrets if s}, key=len, reverse=True))
    return _plain(data, extra, 0)


def secret_env_values(environ: dict[str, str] | None = None) -> tuple[str, ...]:
    env = os.environ if environ is None else environ
    return tuple(v for k, v in env.items()
                 if is_secret_key(k) and len(v) >= _MIN_ENV_SECRET_LEN)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


class TraceWriter:
    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = ensure_outside_git_repo(path)
        self._clock = clock
        self._extra = secret_env_values()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        self._fh = os.fdopen(fd, "a", encoding="utf-8")

    def write(self, run_id: str, step: int | None, kind: str, data: dict) -> dict:
        """Append one event and flush it. Returns the event as written."""
        if self._fh.closed:
            raise ValueError("trace writer is closed")
        if not isinstance(run_id, str) or not run_id:
            raise TypeError("run_id must be a non-empty string")
        if step is not None and (isinstance(step, bool) or not isinstance(step, int)):
            raise TypeError("step must be an int or None")
        if step is not None and step < 0:
            raise ValueError("step must not be negative")
        if not isinstance(kind, str) or not kind:
            raise TypeError("kind must be a non-empty string")
        if not isinstance(data, dict):
            raise TypeError("data must be a dict")
        event = {"ts": _iso(self._clock()), "run_id": run_id, "step": step, "kind": kind,
                 "data": redact(data, self._extra)}
        line = json.dumps(event, ensure_ascii=False, allow_nan=False)
        self._fh.write(line + "\n")
        self._fh.flush()
        return event

    def close(self) -> None:
        self._fh.close()

    def __enter__(self) -> "TraceWriter":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
