"""JSONL run traces with secret redaction, and the refuse-inside-a-git-repo check.

`TraceWriter(path)` appends one JSON object per line:
`{"ts", "run_id", "step", "kind", "data"}`. `ts` is UTC ISO 8601; `run_id` and `kind`
must be simple identifiers that match no secret pattern. Each event is flushed as soon as it is written, and lines
are ASCII-only JSON. The file is set to mode 0600 and any directories created for it
to 0700. A path whose last component is a symlink is refused.

Before writing, `data` is copied into plain JSON values and redacted:
- strings matching the guard's secret patterns (imported from `scripts/guard.py`) are
  replaced with `REDACTED`, and so is a whole PEM private-key block, BEGIN to END;
- values under a secret-named key are replaced whole. A key is secret-named when one
  of its words (split on `_`, `-`, and camelCase) is token, key, secret, password,
  credential, authorization, cookie, bearer, pat, passphrase, or a plural of one,
  contains secret, password, or credential, or ends
  in token, apikey, authkey, accesskey, privatekey, or secretkey: `api_key`,
  `authToken`, `secrets`, `SECRETKEY`. Token counters (`input_tokens`, `max_tokens`,
  ...) are kept by name, and so are words that merely end in "key" (`monkey`);
- the writer first replaces exact copies of values from environment variables named
  like secrets (`*_TOKEN`, `*_API_KEY`, ...), read when the writer is created, then
  applies the patterns.
Containers that contain themselves become "[cycle]". Keys are turned into strings and
redacted, so two keys that end up equal (`3` and `"3"`) keep only the later value.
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
SECRET_KEY_WORDS = frozenset({"token", "tokens", "key", "keys", "secret", "secrets",
                              "password", "passwords", "passwd", "credential", "credentials",
                              "authorization", "cookie", "cookies", "bearer", "pat", "pats",
                              "passphrase", "passphrases"})
_SECRET_KEY_PARTS = ("secret", "password", "passwd", "credential")
_SECRET_KEY_SUFFIXES = ("token", "tokens", "apikey", "authkey", "accesskey", "privatekey",
                        "secretkey")
# Token counters, kept even though they contain the word "tokens".
COUNTER_KEYS = frozenset({"tokens", "input_tokens", "output_tokens", "total_tokens",
                          "max_tokens", "prompt_tokens", "completion_tokens",
                          "cached_tokens"})
# Run ids and event kinds: simple identifiers. Token-shaped ones are refused too
# (`has_secret`), since they are written without redaction.
IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
KIND_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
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


_GUARD_PATTERNS = tuple(rx for _, rx in _load_guard().SECRET_PATTERNS)
# A whole PEM private-key block (the guard's pattern matches only its first line).
_PEM_BLOCK = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?"
                        r"(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S)
SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (_PEM_BLOCK, *_GUARD_PATTERNS)


def has_secret(text: str) -> bool:
    """True if any secret pattern matches somewhere in `text`."""
    return any(rx.search(text) for rx in SECRET_PATTERNS)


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


def _key_words(key: str) -> set[str]:
    return {w.lower() for w in re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])", key)}


def is_secret_key(key: str) -> bool:
    if key.casefold() in COUNTER_KEYS:
        return False
    for word in _key_words(key):
        if (word in SECRET_KEY_WORDS or any(p in word for p in _SECRET_KEY_PARTS)
                or word.endswith(_SECRET_KEY_SUFFIXES)):
            return True
    return False


def _redact_text(text: str, extra: tuple[str, ...]) -> str:
    # Exact environment values first: a pattern matching only a prefix of one would
    # otherwise stop the exact match and leave the rest in place.
    for value in extra:
        text = text.replace(value, REDACTED)
    for rx in SECRET_PATTERNS:
        text = rx.sub(REDACTED, text)
    return text


def _plain(value: Any, extra: tuple[str, ...], depth: int, path: frozenset[int]) -> Any:
    if depth > _MAX_DEPTH:
        return "[too deep]"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, str):
        return _redact_text(value, extra)
    if id(value) in path:  # only containers reach here; strings and numbers returned above
        return "[cycle]"
    path = path | {id(value)}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        value = {f.name: getattr(value, f.name) for f in dataclasses.fields(value)}
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            key = _redact_text(str(k), extra)
            out[key] = REDACTED if is_secret_key(key) else _plain(v, extra, depth + 1, path)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(v, extra, depth + 1, path) for v in value]
    if isinstance(value, PurePath):
        return _redact_text(value.as_posix(), extra)
    return _redact_text(str(value), extra)


def redact(data: Any, extra_secrets: Iterable[str] = ()) -> Any:
    """A redacted copy of `data` made of plain JSON values. The input is not changed."""
    extra = tuple(sorted({s for s in extra_secrets if s}, key=len, reverse=True))
    return _plain(data, extra, 0, frozenset())


def secret_env_values(environ: dict[str, str] | None = None) -> tuple[str, ...]:
    env = os.environ if environ is None else environ
    return tuple(v for k, v in env.items()
                 if is_secret_key(k) and len(v) >= _MIN_ENV_SECRET_LEN)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def make_private_parents(path: Path) -> None:
    """Create any missing parent directories of `path` with mode 0700."""
    missing = []
    for parent in path.parents:
        if parent.exists():
            break
        missing.append(parent)
    for parent in reversed(missing):
        os.mkdir(parent, 0o700)
        os.chmod(parent, 0o700)  # mkdir's mode is reduced by the umask


def open_private(path: Path, flags: int) -> int:
    """Open (creating if needed) without following a symlink, and set mode 0600."""
    fd = os.open(path, flags | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)
    return fd


class TraceWriter:
    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = ensure_outside_git_repo(path)
        self._clock = clock
        self._extra = secret_env_values()
        make_private_parents(self.path)
        fd = open_private(self.path, os.O_WRONLY | os.O_APPEND)
        self._fh = os.fdopen(fd, "a", encoding="ascii")

    def write(self, run_id: str, step: int | None, kind: str, data: dict) -> dict:
        """Append one event and flush it. Returns the event as written."""
        if self._fh.closed:
            raise ValueError("trace writer is closed")
        if not isinstance(run_id, str):
            raise TypeError("run_id must be a string")
        if not IDENT_RE.match(run_id) or has_secret(run_id):
            raise ValueError(f"run_id must match {IDENT_RE.pattern} and not look like a secret")
        if step is not None and (isinstance(step, bool) or not isinstance(step, int)):
            raise TypeError("step must be an int or None")
        if step is not None and step < 0:
            raise ValueError("step must not be negative")
        if not isinstance(kind, str):
            raise TypeError("kind must be a string")
        if not KIND_RE.match(kind) or has_secret(kind):
            raise ValueError(f"kind must match {KIND_RE.pattern} and not look like a secret")
        if not isinstance(data, dict):
            raise TypeError("data must be a dict")
        event = {"ts": _iso(self._clock()), "run_id": run_id, "step": step, "kind": kind,
                 "data": redact(data, self._extra)}
        line = json.dumps(event, ensure_ascii=True, allow_nan=False)
        self._fh.write(line + "\n")
        self._fh.flush()
        return event

    def close(self) -> None:
        self._fh.close()

    def __enter__(self) -> "TraceWriter":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
