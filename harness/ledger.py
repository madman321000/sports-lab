"""SQLite run ledger: one row per harness session (task, branch, status, and counts).

`Ledger(db_path)` creates the `runs` table if needed. `start_run` adds a row with
status "running"; `finish_run` sets the final status ("done", "budget", or "error"),
the stop reason, step and token counts, and cost, exactly once. The task and stop
reason are redacted like trace data before they are stored. Timestamps are UTC ISO
8601. The database file is set to mode 0600, and, like traces, must not be a symlink
or live inside any git working tree (see `harness.trace.ensure_outside_git_repo`).
"""

from __future__ import annotations

import math
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from harness.trace import (IDENT_RE, ensure_outside_git_repo, make_private_parents,
                           open_private, redact)

FINAL_STATUSES = ("done", "budget", "error")
_RUN_ID_RE = IDENT_RE
COLUMNS = ("run_id", "task", "branch", "started_at", "ended_at", "status", "stop_reason",
           "steps", "input_tokens", "output_tokens", "cost_usd")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id        TEXT PRIMARY KEY,
    task          TEXT NOT NULL,
    branch        TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    ended_at      TEXT,
    status        TEXT NOT NULL,
    stop_reason   TEXT,
    steps         INTEGER NOT NULL DEFAULT 0,
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd      REAL NOT NULL DEFAULT 0
)
"""


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _check_run_id(run_id: Any) -> None:
    if not isinstance(run_id, str):
        raise TypeError("run_id must be a string")
    if not _RUN_ID_RE.match(run_id):
        raise ValueError(f"run_id must match {_RUN_ID_RE.pattern}: {run_id!r}")


def _check_count(name: str, value: Any) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int")
    if value < 0:
        raise ValueError(f"{name} must not be negative")


class Ledger:
    def __init__(self, db_path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = ensure_outside_git_repo(db_path)
        self._clock = clock
        make_private_parents(self.path)
        os.close(open_private(self.path, os.O_WRONLY))
        self._con = sqlite3.connect(self.path)
        self._con.row_factory = sqlite3.Row
        with self._con:
            self._con.execute(_SCHEMA)

    def start_run(self, run_id: str, task: str, branch: str) -> None:
        _check_run_id(run_id)
        if not isinstance(task, str):
            raise TypeError("task must be a string")
        if not isinstance(branch, str) or not branch:
            raise TypeError("branch must be a non-empty string")
        try:
            with self._con:
                self._con.execute(
                    "INSERT INTO runs (run_id, task, branch, started_at, status) "
                    "VALUES (?, ?, ?, ?, 'running')",
                    (run_id, redact(task), branch, _iso(self._clock())))
        except sqlite3.IntegrityError:
            raise ValueError(f"run already exists: {run_id!r}") from None

    def finish_run(self, run_id: str, *, status: str, stop_reason: str | None, steps: int,
                   input_tokens: int, output_tokens: int, cost_usd: float) -> None:
        _check_run_id(run_id)
        if status not in FINAL_STATUSES:
            raise ValueError(f"status must be one of {FINAL_STATUSES}: {status!r}")
        if stop_reason is not None and not isinstance(stop_reason, str):
            raise TypeError("stop_reason must be a string or None")
        for name, value in (("steps", steps), ("input_tokens", input_tokens),
                            ("output_tokens", output_tokens)):
            _check_count(name, value)
        if isinstance(cost_usd, bool) or not isinstance(cost_usd, (int, float)):
            raise TypeError("cost_usd must be a number")
        if not math.isfinite(cost_usd) or cost_usd < 0:
            raise ValueError("cost_usd must be finite and not negative")
        row = self.get_run(run_id)
        if row is None:
            raise KeyError(run_id)
        if row["status"] != "running":
            raise ValueError(f"run already finished: {run_id!r}")
        with self._con:
            self._con.execute(
                "UPDATE runs SET ended_at = ?, status = ?, stop_reason = ?, steps = ?, "
                "input_tokens = ?, output_tokens = ?, cost_usd = ? "
                "WHERE run_id = ? AND status = 'running'",
                (_iso(self._clock()), status,
                 None if stop_reason is None else redact(stop_reason), steps, input_tokens,
                 output_tokens, float(cost_usd), run_id))

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        if not isinstance(run_id, str):
            raise TypeError("run_id must be a string")
        cur = self._con.execute(f"SELECT {', '.join(COLUMNS)} FROM runs WHERE run_id = ?",
                                (run_id,))
        row = cur.fetchone()
        return dict(row) if row is not None else None

    def list_runs(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Runs in start order, oldest first; with `limit`, only the newest `limit`."""
        if limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, int):
                raise TypeError("limit must be an int or None")
            if limit < 1:
                raise ValueError("limit must be at least 1")
        sql = f"SELECT {', '.join(COLUMNS)} FROM runs ORDER BY started_at DESC, rowid DESC"
        params: tuple = ()
        if limit is not None:
            sql += " LIMIT ?"
            params = (limit,)
        return [dict(r) for r in reversed(self._con.execute(sql, params).fetchall())]

    def close(self) -> None:
        self._con.close()

    def __enter__(self) -> "Ledger":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
