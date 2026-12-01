"""Loading and validating raw nflverse CSVs (M1 module 2).

`load_csv(path, dataset)` reads one raw file written by `sources.fetch`: a regular
file (symlinks, FIFOs, and directories refused) of at most `max_bytes`, UTF-8 with
an optional byte-order mark, parsed with `csv`. The header must name every column
in `dataset.required_columns`, once each, and every row must have exactly as many
fields as the header; anything else raises ValueError, so a renamed or truncated
upstream file fails closed instead of loading half a table. All values stay strings
(`Table`); typing happens where they are used.

`validate(table, dataset, season)` returns a `ValidationReport` that collects every
problem, one `Problem(kind, count, detail)` per kind, sorted by kind:

- `missing_value`: a key column is empty;
- `duplicate_key`: two rows share the dataset's key (for `player_week`:
  `player_id, season, week, season_type`); `count` is the number of extra rows;
- `bad_value`: a season or week that is not an integer;
- `week_range`: a week outside 1..`MAX_WEEK`;
- `season_mismatch`: in a per-season file, a row from another season;
- `row_count`: the season's rows fall outside `dataset.row_bounds`;
- `empty_week`: a week with no rows between the season's first and last week.

A dataset that is one file for all seasons (`schedules`) is checked only on the rows
of `season`. `ok` is true only when there are no problems. Details name a few
example keys and are capped; reports stay in the owner's terminal or the private
directory and never go into git.
"""

from __future__ import annotations

import csv
import io
import os
import stat
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping

from research.nfl.sources import MAX_SEASON, MIN_SEASON, Dataset

MAX_CSV_BYTES = 500_000_000
MAX_WEEK = 22  # regular season (at most 18 weeks) plus the playoffs
MAX_EXAMPLES = 5
MAX_DETAIL_CHARS = 300
KINDS = ("bad_value", "duplicate_key", "empty_week", "missing_value", "row_count",
         "season_mismatch", "week_range")


@dataclass(frozen=True)
class Table:
    dataset: str
    columns: tuple[str, ...]
    rows: tuple[Mapping[str, str], ...]


@dataclass(frozen=True)
class Problem:
    kind: str  # one of KINDS
    count: int
    detail: str  # a few examples, capped; private


@dataclass(frozen=True)
class ValidationReport:
    dataset: str
    season: int
    rows: int  # rows checked for this season
    problems: tuple[Problem, ...]

    @property
    def ok(self) -> bool:
        return not self.problems


def _read_bytes(path: str | Path, max_bytes: int) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ValueError(f"cannot open {path}: {exc.strerror}") from None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
        os.close(fd)
        raise ValueError(f"{path} must be a regular file of at most {max_bytes} bytes")
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"{path} is larger than {max_bytes} bytes")
    return data


def load_csv(path: str | Path, dataset: Dataset, *, max_bytes: int = MAX_CSV_BYTES) -> Table:
    """Read a raw CSV strictly; ValueError on anything malformed or missing."""
    try:
        text = _read_bytes(path, max_bytes).decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path} is not UTF-8: {exc}") from None
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError(f"{path} is empty") from None
    except csv.Error as exc:
        raise ValueError(f"{path}: bad CSV header: {exc}") from None
    columns = tuple(header)
    repeated = sorted(c for c, n in Counter(columns).items() if n > 1)
    if repeated:
        raise ValueError(f"{path}: repeated columns {repeated}")
    missing = [c for c in dataset.required_columns if c not in columns]
    if missing:
        raise ValueError(f"{path}: missing required columns for {dataset.name}: {missing}")
    rows = []
    try:
        for line, values in enumerate(reader, start=2):
            if len(values) != len(columns):
                raise ValueError(f"{path}: row {line} has {len(values)} fields, the header "
                                 f"has {len(columns)}")
            rows.append(dict(zip(columns, values)))
    except csv.Error as exc:
        raise ValueError(f"{path}: bad CSV: {exc}") from None
    return Table(dataset=dataset.name, columns=columns, rows=tuple(rows))


def _int(value: str) -> int | None:
    value = value.strip()
    if not value or not value.lstrip("-").isdigit():
        return None
    return int(value)


class _Problems:
    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()
        self.examples: dict[str, list[str]] = {}

    def add(self, kind: str, example: str, count: int = 1) -> None:
        self.counts[kind] += count
        examples = self.examples.setdefault(kind, [])
        if len(examples) < MAX_EXAMPLES:
            examples.append(example)

    def report(self) -> tuple[Problem, ...]:
        problems = []
        for kind in sorted(self.counts):
            detail = "; ".join(self.examples[kind])
            if self.counts[kind] > len(self.examples[kind]):
                detail += f"; and {self.counts[kind] - len(self.examples[kind])} more"
            if len(detail) > MAX_DETAIL_CHARS:
                detail = detail[:MAX_DETAIL_CHARS - 3] + "..."
            problems.append(Problem(kind, self.counts[kind], detail))
        return tuple(problems)


def _key(row: Mapping[str, str], columns: Iterable[str]) -> tuple[str, ...]:
    return tuple(row[c].strip() for c in columns)


def validate(table: Table, dataset: Dataset, season: int) -> ValidationReport:
    """Check one season of `table`; every problem is collected (see the module doc)."""
    if not isinstance(table, Table) or table.dataset != dataset.name:
        raise ValueError(f"the table was not loaded for {dataset.name}")
    if isinstance(season, bool) or not isinstance(season, int):
        raise TypeError(f"season must be an int, not {season!r}")
    if not MIN_SEASON <= season <= MAX_SEASON:
        raise ValueError(f"season must be in {MIN_SEASON}..{MAX_SEASON}: {season}")
    problems = _Problems()
    has_season = "season" in table.columns
    rows = []
    for index, row in enumerate(table.rows, start=2):
        row_season = _int(row["season"]) if has_season else season
        if has_season and row_season is None:
            problems.add("bad_value", f"row {index}: season {row['season']!r}")
            continue
        if row_season != season:
            if dataset.per_season:
                problems.add("season_mismatch", f"row {index}: season {row_season}")
            continue
        rows.append((index, row))

    keys: Counter[tuple[str, ...]] = Counter()
    weeks: Counter[int] = Counter()
    for index, row in rows:
        key = _key(row, dataset.key_columns)
        if any(not part for part in key):
            empty = [c for c, part in zip(dataset.key_columns, key) if not part]
            problems.add("missing_value", f"row {index}: empty {', '.join(empty)}")
        else:
            keys[key] += 1
        if "week" in table.columns and row["week"].strip():
            week = _int(row["week"])
            if week is None:
                problems.add("bad_value", f"row {index}: week {row['week']!r}")
            elif not 1 <= week <= MAX_WEEK:
                problems.add("week_range", f"row {index}: week {week}")
            else:
                weeks[week] += 1
    for key, n in sorted(keys.items()):
        if n > 1:
            problems.add("duplicate_key", "/".join(key), count=n - 1)

    low, high = dataset.row_bounds
    if not low <= len(rows) <= high:
        problems.add("row_count", f"{len(rows)} rows for {season}, expected {low}..{high}")
    if weeks:
        for week in range(min(weeks), max(weeks) + 1):
            if week not in weeks:
                problems.add("empty_week", f"week {week}")
    return ValidationReport(dataset=dataset.name, season=season, rows=len(rows),
                            problems=problems.report())
