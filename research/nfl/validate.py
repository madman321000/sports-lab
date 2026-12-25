"""Loading and validating raw nflverse CSVs (M1 module 2).

`load_csv(path, dataset)` reads one raw file written by `sources.fetch`: a regular
file (symlinks, FIFOs, and directories refused) of at most `max_bytes`, UTF-8 with
an optional byte-order mark, parsed with `csv`. The header must name every column
in `dataset.required_columns`, once each, and every row must have exactly as many
fields as the header; anything else raises ValueError, so a renamed column, a cut-off
record, or an unterminated quote fails closed. (A file cut exactly at a line break
still loads; the row-count and per-week checks below, and the manifest sha256, are
what catch that.) All values stay strings
(`Table`); typing happens where they are used.

Upstream files carry a few rows that are not player or game records, so `load_csv`
drops three kinds of row and records each one in `Table.dropped` with its season. Only
a row whose season is a plain integer is dropped; any other row is kept, so
`validate` flags it and nothing is lost uncounted:

- `blank_id`: an identity key column (any key column other than season, week,
  `season_type`, and `game_type`, for example `player_id` or `gsis_id`) is empty.
  A blank season or week is never dropped; it stays a problem below.
- `exact_duplicate`: every value repeats an earlier row. Rows that share a key but
  differ anywhere are kept and flagged as `duplicate_key`.
- `superseded` (`injuries` only): a report updated during the week appears more than
  once under the same key. When every row of such a group has a parseable
  `date_modified` and the latest is unique, that row is kept and the others are
  dropped. A blank or unparseable `date_modified`, or a tie for the latest, drops
  nothing from the group, so `duplicate_key` still reports it.

`validate(table, dataset, season)` returns a `ValidationReport` that collects every
problem, one `Problem(kind, count, detail)` per kind, sorted by kind, and the
season's dropped-row counts in `dropped`:

- `missing_value`: a season or week key column, or the week, is empty;
- `dropped_rows`: `load_csv` dropped more rows than `MAX_DROPPED_FRACTION` of the
  season's kept rows (a broken file, not a few stray upstream rows);
- `duplicate_key`: two rows share the dataset's key (for `player_week`:
  `player_id, season, week, season_type`); `count` is the number of extra rows;
- `bad_value`: a season or week that is not a plain integer (digits, optional minus),
  or a `season_type`/`game_type` outside `SEASON_TYPES`;
- `week_range`: a week outside 1..`MAX_WEEK`;
- `season_mismatch`: in a per-season file, a row from another season, kept or
  dropped;
- `row_count`: the season's rows fall outside `dataset.row_bounds`;
- `empty_week`: a regular-season week with no rows, from week 1 to the last one seen;
- `thin_week`: a regular-season week before the last one seen with fewer than
  `THIN_WEEK_FRACTION` of the median regular-season week's rows (a partly ingested
  week). Regular-season rows are those whose `season_type` or `game_type` is `REG`
  (all rows when neither column exists); playoff weeks are not compared. The last
  week seen is exempt because it may be in progress (a mid-week fetch).

The week checks (`bad_value` and `missing_value` for weeks, `week_range`,
`empty_week`, `thin_week`) run only for datasets that require a `week` column, that
is, those with rows per week; in `rosters`, week is the last week a player was listed.

Season and week compare as numbers in keys ("01" is week 1). Rows of another season
are left out of every other check. The last week is not checked against a full
season, because the current season is still in progress; the season row bounds catch
large gaps.

A dataset that is one file for all seasons (`schedules`) is checked only on the rows
of `season`. `ok` is true only when there are no problems. Details name a few
examples (keys escaped with `repr`), counted by record, and are capped; reports stay
in the owner's terminal or the private directory and never go into git.
"""

from __future__ import annotations

import csv
import io
import os
import re
import stat
import statistics
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping

from research.nfl.sources import DEFAULT_MAX_BYTES, MAX_SEASON, MIN_SEASON, Dataset

MAX_CSV_BYTES = DEFAULT_MAX_BYTES  # load what fetch accepted, and no more
MAX_WEEK = 22  # regular season (at most 18 weeks) plus the playoffs
MAX_EXAMPLES = 5
MAX_DETAIL_CHARS = 300
THIN_WEEK_FRACTION = 0.5  # a regular-season week below this share of the median week
MAX_DROPPED_FRACTION = 0.01  # dropped rows above this share of a season's kept rows fail
DROP_KINDS = ("blank_id", "exact_duplicate", "superseded")
UPDATED_DATASETS = frozenset({"injuries"})  # reports re-issued during the week
UPDATE_COLUMN = "date_modified"
# Key columns that place a row in a season or week; blank ones are problems, not drops.
_PLACEMENT_COLUMNS = frozenset({"season", "week", "season_type", "game_type"})
REGULAR = "REG"
# season_type (player_week) and game_type (schedules, injuries, snaps) values.
SEASON_TYPES = frozenset({"REG", "POST", "WC", "DIV", "CON", "SB"})
_INT_RE = re.compile(r"^-?[0-9]+$")
KINDS = ("bad_value", "dropped_rows", "duplicate_key", "empty_week", "missing_value",
         "row_count", "season_mismatch", "thin_week", "week_range")


@dataclass(frozen=True)
class Table:
    dataset: str
    columns: tuple[str, ...]
    rows: tuple[Mapping[str, str], ...]
    dropped: tuple[tuple[str, str], ...] = ()  # (kind, raw season) per dropped row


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
    dropped: tuple[tuple[str, int], ...] = ()  # (kind, count) for this season, by kind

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
    ids = [c for c in dataset.key_columns if c not in _PLACEMENT_COLUMNS]
    rows = []
    dropped = []
    seen: set[tuple[str, ...]] = set()
    try:
        for values in reader:
            if len(values) != len(columns):
                raise ValueError(f"{path}: the record ending on line {reader.line_num} has "
                                 f"{len(values)} fields, the header has {len(columns)}")
            row = dict(zip(columns, values))
            season = row.get("season", "")
            # Only rows placed in a season are dropped, so each drop is counted for its
            # season; a row without one is kept and flagged by `validate`.
            if _int(season) is not None:
                if any(not row[c].strip() for c in ids):
                    dropped.append(("blank_id", season))
                    continue
                record = tuple(values)
                if record in seen:
                    dropped.append(("exact_duplicate", season))
                    continue
                seen.add(record)
            rows.append(row)
    except csv.Error as exc:
        raise ValueError(f"{path}: bad CSV: {exc}") from None
    if dataset.name in UPDATED_DATASETS:
        rows, superseded = _drop_superseded(rows, dataset)
        dropped.extend(superseded)
    return Table(dataset=dataset.name, columns=columns, rows=tuple(rows),
                 dropped=tuple(dropped))


def _parse_time(value: str) -> datetime | None:
    """A timestamp as an aware datetime (naive means UTC), or None (never raises)."""
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _drop_superseded(rows: list[dict[str, str]],
                     dataset: Dataset) -> tuple[list[dict[str, str]], list[tuple[str, str]]]:
    """Drop every row but the latest of each key group whose times all parse and whose latest time is unique."""
    groups: dict[tuple[str, ...], list[int]] = {}
    for index, row in enumerate(rows):
        if _int(row["season"]) is None:
            continue
        key = _key(row, dataset.key_columns)
        if all(key):
            groups.setdefault(key, []).append(index)
    superseded: set[int] = set()
    for indexes in groups.values():
        if len(indexes) < 2:
            continue
        times = [_parse_time(rows[i][UPDATE_COLUMN]) for i in indexes]
        if any(t is None for t in times) or times.count(max(times)) > 1:
            continue
        latest = max(range(len(indexes)), key=times.__getitem__)
        superseded.update(i for n, i in enumerate(indexes) if n != latest)
    kept = [row for i, row in enumerate(rows) if i not in superseded]
    return kept, [("superseded", rows[i]["season"]) for i in sorted(superseded)]


def _int(value: str) -> int | None:
    """An ASCII integer, or None (never raises)."""
    value = value.strip()
    return int(value) if _INT_RE.match(value) else None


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


_NUMERIC_KEYS = ("season", "week")


def _key(row: Mapping[str, str], columns: Iterable[str]) -> tuple[str, ...]:
    """The row's key; season and week compare as numbers, so "01" equals "1"."""
    parts = []
    for c in columns:
        value = row[c].strip()
        number = _int(value) if c in _NUMERIC_KEYS else None
        parts.append(str(number) if number is not None else value)
    return tuple(parts)


def validate(table: Table, dataset: Dataset, season: int) -> ValidationReport:
    """Check one season of `table`; every problem is collected (see the module doc)."""
    if not isinstance(table, Table) or table.dataset != dataset.name:
        raise ValueError(f"the table was not loaded for {dataset.name}")
    if isinstance(season, bool) or not isinstance(season, int):
        raise TypeError(f"season must be an int, not {season!r}")
    if not MIN_SEASON <= season <= MAX_SEASON:
        raise ValueError(f"season must be in {MIN_SEASON}..{MAX_SEASON}: {season}")
    if "season" not in table.columns:
        raise ValueError(f"{dataset.name}: the table has no season column")
    problems = _Problems()
    rows = []
    for record, row in enumerate(table.rows, start=1):
        row_season = _int(row["season"])
        if row_season is None:
            problems.add("bad_value", f"record {record}: season {row['season']!r}")
            continue
        if row_season != season:
            if dataset.per_season:
                problems.add("season_mismatch", f"record {record}: season {row_season}")
            continue  # other seasons are left out of every other check
        rows.append((record, row))
    if dataset.per_season:  # dropped rows of another season are mismatches too
        for kind, raw in table.dropped:
            if _int(raw) != season:
                problems.add("season_mismatch", f"a dropped {kind} row: season {_int(raw)}")

    # Week checks apply to datasets with a row per week. In rosters, for example, week
    # is the last week a player was listed, not a count of rows per week.
    has_weeks = "week" in dataset.required_columns
    type_column = next((c for c in ("season_type", "game_type") if c in table.columns), None)
    keys: Counter[tuple[str, ...]] = Counter()
    regular_weeks: Counter[int] = Counter()
    for record, row in rows:
        key = _key(row, dataset.key_columns)
        if any(not part for part in key):
            empty = [c for c, part in zip(dataset.key_columns, key) if not part]
            problems.add("missing_value", f"record {record}: empty {', '.join(empty)}")
        else:
            keys[key] += 1
        if not has_weeks:
            continue
        kind = row[type_column].strip() if type_column else REGULAR
        if kind not in SEASON_TYPES:
            problems.add("bad_value", f"record {record}: {type_column} {kind!r}")
            continue
        if not row["week"].strip():
            if "week" not in dataset.key_columns:  # already counted as an empty key
                problems.add("missing_value", f"record {record}: empty week")
            continue
        week = _int(row["week"])
        if week is None:
            problems.add("bad_value", f"record {record}: week {row['week']!r}")
        elif not 1 <= week <= MAX_WEEK:
            problems.add("week_range", f"record {record}: week {week}")
        elif kind == REGULAR:
            regular_weeks[week] += 1
    for key, n in sorted(keys.items()):
        if n > 1:
            problems.add("duplicate_key", repr("/".join(key)), count=n - 1)

    dropped = Counter(kind for kind, raw in table.dropped if _int(raw) == season)
    total = sum(dropped.values())
    if total > MAX_DROPPED_FRACTION * len(rows):
        problems.add("dropped_rows", f"{total} rows dropped for {season}, {len(rows)} kept",
                     count=total)
    low, high = dataset.row_bounds
    if not low <= len(rows) <= high:
        problems.add("row_count", f"{len(rows)} rows for {season}, expected {low}..{high}")
    if regular_weeks:
        # Regular-season weeks run from 1 to the last week seen, each with a share of
        # the median week's rows; playoff weeks are small by nature and not compared.
        median = statistics.median(regular_weeks.values())
        last = max(regular_weeks)
        for week in range(1, last + 1):
            count = regular_weeks.get(week, 0)
            if count == 0:
                problems.add("empty_week", f"week {week}")
            elif week < last and count < THIN_WEEK_FRACTION * median:
                problems.add("thin_week", f"week {week}: {count} rows, median {median:g}")
    return ValidationReport(dataset=dataset.name, season=season, rows=len(rows),
                            problems=problems.report(),
                            dropped=tuple((k, dropped[k]) for k in DROP_KINDS if dropped[k]))
