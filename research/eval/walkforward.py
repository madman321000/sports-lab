"""Walk-forward evaluation over player-week rows (M1 module 3, protected from module 6).

`splits(seasons, weeks)` yields `(season, week)` pairs in walk-forward order only:
seasons ascending, and weeks ascending within each season.

`History(rows, season, week)` is the read-only view a predictor gets. It keeps only
the rows strictly before `(season, week)` (season and week compared as numbers,
playoff weeks included in their season), copies each one into a read-only mapping,
and sorts them in walk-forward order (ties by player id), so no History method or
attribute can reach a row at or after the cutoff: such rows are not in the copy.
History itself does not drop the holdout; `evaluate` does, so predictors get a
History only through `evaluate`. `player_rows(player)`
and `values(player, stat, *, season=None)` read one player's rows and numeric
values. A row whose season or week is not a plain integer, or a value that is not a
finite number, is a ValueError.

`evaluate(predictor, table, seasons, positions, stats, *, allow_holdout=False)`
walks every regular-season week of `seasons` that has rows in the player-week
`table`. For each target row of a requested position (sorted by player id) and each
requested stat (sorted), it calls `predictor(History, player_id, stat)` and compares
the result with the actual value. A prediction of None is counted as skipped, not as
an error; anything else must be a finite int or float. Requesting `HOLDOUT_SEASON`
raises `HoldoutError`, and holdout rows are dropped before any `History` is built,
unless `allow_holdout` is set, which only the owner's final confirmation run does.

`ErrorTable` holds one `ErrorCell(position, stat, count, skipped, mae)` per requested
position and stat, sorted, with a deterministic CSV rendering (`to_csv`).
`save_error_table(table, private_dir, run_id)` writes it to
`<private>/evals/baselines/<run-id>.csv` (directories 0700, file 0600, never
overwritten). Error tables are private: never in git or PR text.

Predictors run in this process and are trusted code: the History API is the
boundary, not a sandbox, so Python introspection (frames, `gc`, `inspect`) could
still reach evaluate's own variables. Scoring untrusted predictors needs a separate
process or a check on the predictor's code first.

The constants that decide what is evaluated (seasons, weeks, the regular-season
type, the holdout) are defined here, so they are protected with this module.
"""

from __future__ import annotations

import bisect
import csv
import io
import math
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Iterable, Iterator, Mapping

from harness.workspace import RUN_ID_RE, ensure_private_layout
from research.nfl.validate import Table

HOLDOUT_SEASON = 2025  # locked: the last complete season (M1 spec, open question 3)
MIN_SEASON, MAX_SEASON = 1999, 2100
MAX_WEEK = 22  # regular season (at most 18 weeks) plus the playoffs
REGULAR = "REG"  # the season_type of target rows
REQUIRED_COLUMNS = ("player_id", "position", "season", "week", "season_type")
CSV_HEADER = ("position", "stat", "count", "skipped", "mae")
_INT_RE = re.compile(r"^-?[0-9]+$")
_NUMBER_RE = re.compile(r"^-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?$")

Predictor = Callable[["History", str, str], Any]


class HoldoutError(RuntimeError):
    """The holdout season was requested without the owner's flag."""


def _int(value: Any, what: str) -> int:
    text = value.strip() if isinstance(value, str) else ""
    if not _INT_RE.match(text):
        raise ValueError(f"{what} is not a plain integer: {value!r}")
    return int(text)


def _number(value: Any, what: str) -> float:
    text = value.strip() if isinstance(value, str) else ""
    if not _NUMBER_RE.match(text):
        raise ValueError(f"{what} is not a number: {value!r}")
    number = float(text)
    if not math.isfinite(number):
        raise ValueError(f"{what} is not finite: {value!r}")
    return number


def _row_key(row: Mapping[str, str], what: str = "row") -> tuple[int, int]:
    try:
        return _int(row["season"], f"{what} season"), _int(row["week"], f"{what} week")
    except KeyError as exc:
        raise ValueError(f"{what} has no {exc.args[0]} column") from None


def _check_int(value: Any, low: int, high: int, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{what} must be an int, not {value!r}")
    if not low <= value <= high:
        raise ValueError(f"{what} must be in {low}..{high}: {value}")
    return value


def splits(seasons: Iterable[int], weeks: Iterable[int]) -> Iterator[tuple[int, int]]:
    """Every (season, week) pair, in walk-forward order only."""
    checked_seasons = sorted({_check_int(s, MIN_SEASON, MAX_SEASON, "season") for s in seasons})
    checked_weeks = sorted({_check_int(w, 1, MAX_WEEK, "week") for w in weeks})
    return iter([(s, w) for s in checked_seasons for w in checked_weeks])


class History:
    """Read-only player-week rows strictly before (season, week), in walk-forward order."""

    __slots__ = ("_season", "_week", "_rows", "_keys", "_by_player")

    def __init__(self, rows: Iterable[Mapping[str, str]], season: int, week: int) -> None:
        _check_int(season, MIN_SEASON, MAX_SEASON, "season")
        _check_int(week, 1, MAX_WEEK, "week")
        kept = []
        for record, row in enumerate(rows, start=1):
            key = _row_key(row, f"row {record}")
            if key < (season, week):
                kept.append((key, MappingProxyType(dict(row))))
        kept.sort(key=lambda pair: (pair[0], pair[1].get("player_id", "").strip()))
        self._init(season, week, tuple(r for _, r in kept), tuple(k for k, _ in kept))

    @classmethod
    def _of(cls, season: int, week: int, rows: tuple[Mapping[str, str], ...],
            keys: tuple[tuple[int, int], ...]) -> History:
        """Build from rows already read-only, sorted, and cut before (season, week)."""
        history = object.__new__(cls)
        history._init(season, week, rows, keys)
        return history

    def _init(self, season: int, week: int, rows: tuple[Mapping[str, str], ...],
              keys: tuple[tuple[int, int], ...]) -> None:
        if keys and keys[-1] >= (season, week):
            raise ValueError("a History holds only rows before its cutoff")
        object.__setattr__(self, "_season", season)
        object.__setattr__(self, "_week", week)
        object.__setattr__(self, "_rows", rows)
        object.__setattr__(self, "_keys", keys)
        object.__setattr__(self, "_by_player", None)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("History is read-only")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("History is read-only")

    @property
    def season(self) -> int:
        return self._season

    @property
    def week(self) -> int:
        return self._week

    @property
    def rows(self) -> tuple[Mapping[str, str], ...]:
        return self._rows

    def _player_index(self) -> dict[str, tuple[tuple[tuple[int, int], Mapping[str, str]], ...]]:
        if self._by_player is None:
            index: dict[str, list] = {}
            for key, row in zip(self._keys, self._rows):
                index.setdefault(row.get("player_id", "").strip(), []).append((key, row))
            object.__setattr__(self, "_by_player",
                               {p: tuple(pairs) for p, pairs in index.items()})
        return self._by_player

    def player_rows(self, player: str) -> tuple[Mapping[str, str], ...]:
        """The player's rows before the cutoff, in walk-forward order."""
        return tuple(row for _, row in self._player_index().get(player, ()))

    def values(self, player: str, stat: str, *, season: int | None = None) -> tuple[float, ...]:
        """The player's `stat` values before the cutoff (only `season`'s, if given)."""
        out = []
        for (row_season, row_week), row in self._player_index().get(player, ()):
            if season is None or row_season == season:
                out.append(_number(row[stat], f"{player} {stat} in {row_season} week "
                                              f"{row_week}"))
        return tuple(out)


@dataclass(frozen=True)
class ErrorCell:
    position: str
    stat: str
    count: int  # predictions scored
    skipped: int  # predictions of None (no history)
    mae: float | None  # None when nothing was scored


@dataclass(frozen=True)
class ErrorTable:
    cells: tuple[ErrorCell, ...]  # sorted by (position, stat)

    def cell(self, position: str, stat: str) -> ErrorCell | None:
        for cell in self.cells:
            if (cell.position, cell.stat) == (position, stat):
                return cell
        return None

    def to_csv(self) -> str:
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(CSV_HEADER)
        for c in self.cells:
            writer.writerow((c.position, c.stat, c.count, c.skipped,
                             "" if c.mae is None else f"{c.mae:.6f}"))
        return out.getvalue()


def _names(values: Iterable[str], what: str) -> list[str]:
    if isinstance(values, str):
        raise TypeError(f"{what} must be a list of names, not a string")
    names = set()
    for value in values:
        if not isinstance(value, str):
            raise TypeError(f"{what} must be strings: {value!r}")
        if not value.strip() or value != value.strip():
            raise ValueError(f"{what} must be non-empty names without spaces: {value!r}")
        names.add(value)
    if not names:
        raise ValueError(f"no {what} requested")
    return sorted(names)


def _prediction(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{what}: a prediction must be an int, a float, or None: {value!r}")
    if not math.isfinite(value):
        raise ValueError(f"{what}: a prediction must be finite: {value!r}")
    return float(value)


def evaluate(predictor: Predictor, table: Table, seasons: Iterable[int],
             positions: Iterable[str], stats: Iterable[str], *,
             allow_holdout: bool = False) -> ErrorTable:
    """Walk forward over `seasons` and score `predictor` by position and stat."""
    if not callable(predictor):
        raise TypeError("predictor must be callable")
    if not isinstance(table, Table) or table.dataset != "player_week":
        raise ValueError("evaluate needs a player_week table")
    if not isinstance(allow_holdout, bool):
        raise TypeError("allow_holdout must be a bool")
    season_list = [s for s, _ in splits(seasons, [1])]
    if HOLDOUT_SEASON in season_list and not allow_holdout:
        raise HoldoutError(f"season {HOLDOUT_SEASON} is the locked holdout")
    position_list = _names(positions, "positions")
    stat_list = _names(stats, "stats")
    missing = [c for c in (*REQUIRED_COLUMNS, *stat_list) if c not in table.columns]
    if missing:
        raise ValueError(f"the table has no columns {missing}")

    pairs = []
    for record, row in enumerate(table.rows, start=1):
        key = _row_key(row, f"record {record}")
        if key[0] == HOLDOUT_SEASON and not allow_holdout:
            continue  # the holdout never reaches a History
        pairs.append((key, MappingProxyType(dict(row))))
    pairs.sort(key=lambda pair: (pair[0], pair[1]["player_id"].strip()))
    keys = tuple(k for k, _ in pairs)
    rows = tuple(r for _, r in pairs)

    wanted_seasons, wanted_positions = set(season_list), set(position_list)
    targets: dict[tuple[int, int], list[Mapping[str, str]]] = {}
    for key, row in pairs:
        if (key[0] in wanted_seasons and row["season_type"].strip() == REGULAR
                and row["position"].strip() in wanted_positions):
            targets.setdefault(key, []).append(row)

    errors = {(p, s): [] for p in position_list for s in stat_list}
    skipped = {(p, s): 0 for p in position_list for s in stat_list}
    weeks = {week for _, week in targets}
    for season, week in splits(season_list, weeks):
        target = targets.get((season, week))
        if not target:
            continue
        cut = bisect.bisect_left(keys, (season, week))
        history = History._of(season, week, rows[:cut], keys[:cut])
        for row in sorted(target, key=lambda r: r["player_id"].strip()):
            player, position = row["player_id"].strip(), row["position"].strip()
            for stat in stat_list:
                what = f"{player} {stat} in {season} week {week}"
                actual = _number(row[stat], what)
                predicted = predictor(history, player, stat)
                if predicted is None:
                    skipped[(position, stat)] += 1
                else:
                    errors[(position, stat)].append(abs(_prediction(predicted, what) - actual))

    cells = tuple(
        ErrorCell(position=p, stat=s, count=len(errors[(p, s)]), skipped=skipped[(p, s)],
                  mae=math.fsum(errors[(p, s)]) / len(errors[(p, s)]) if errors[(p, s)]
                  else None)
        for p, s in sorted(errors))
    return ErrorTable(cells=cells)


def save_error_table(table: ErrorTable, private_dir: str | Path, run_id: str) -> Path:
    """Write `table` to <private>/evals/baselines/<run-id>.csv; never overwrite."""
    if not isinstance(table, ErrorTable):
        raise TypeError("table must be an ErrorTable")
    if not isinstance(run_id, str):
        raise TypeError("run_id must be a string")
    if not RUN_ID_RE.match(run_id):
        raise ValueError(f"run_id must match {RUN_ID_RE.pattern}")
    private = ensure_private_layout(private_dir)  # refuses paths inside a git tree
    directory = private / "evals" / "baselines"
    if os.path.islink(directory):
        raise ValueError(f"refusing a report directory that is a symlink: {directory}")
    if not os.path.lexists(directory):
        os.mkdir(directory, 0o700)
    elif not directory.is_dir():
        raise ValueError(f"not a directory: {directory}")
    os.chmod(directory, 0o700)
    path = directory / f"{run_id}.csv"
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(table.to_csv())
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)  # mkstemp's mode already; stated, not assumed
        os.link(tmp, path)  # FileExistsError if the run already has a report
    finally:
        os.unlink(tmp)
    return path
