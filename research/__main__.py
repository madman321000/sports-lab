"""Command line for M1 data and evaluation: `python3 -m research <command>`.

Every command needs `$SPORTS_LAB_PRIVATE_DIR` (outside any git working tree) and
reads or writes only there. `--seasons` is one season (`2023`) or an inclusive range
(`2018-2024`).

- `ingest --seasons A-B [--datasets ...]` downloads the registered nflverse datasets
  (default: all) with `sources.fetch`; `schedules` is one file for all seasons and is
  fetched once. This is the only command that uses the network, and only the owner
  runs it. It stops at the first failed download. Exit 0 when every file was fetched,
  1 when a download failed, 2 on a usage or setup error.
- `validate --seasons A-B [--datasets ...]` loads each raw file with
  `validate.load_csv` and checks each season with `validate.validate`, printing one
  line per dataset and season, with the rows `load_csv` dropped (blank ids, exact
  duplicates, and superseded injury reports) and every problem kind, count, and detail. Exit 0 when
  all are ok, 1 when any has problems or is missing or unreadable, 2 on a usage or
  setup error.
- `baselines --seasons A-B [--positions ...] [--stats ...] [--baselines ...]
  [--last-n N] [--run-id ID]` loads the `player_week` files of the requested seasons
  (only those, so `last_n` at the first season's start has no history and is
  skipped), runs `walkforward.evaluate` for each baseline (`season_to_date` saved as
  `<run-id>-std.csv`, `last_n` as `<run-id>-last<N>.csv`), prints each error table,
  and saves it with `save_error_table` under `<private>/evals/baselines/`. Runs are
  deterministic: the same seasons and options give byte-identical CSVs. A run id that
  already has a report is refused before anything is written. It does not validate
  what it loads (a row of another season in a file would be scored twice), so run
  `validate` on the same seasons first. Exit 0 on success, 2 on any error.

`validate` and `baselines` refuse a range that includes `HOLDOUT_SEASON` before
reading any file (exit 2), and never validate or report the holdout season (the
all-seasons `schedules` file is loaded whole, but only the requested seasons are
checked); only `ingest` may download the holdout season, so it exists
for the owner's final confirmation run. Error tables and validation details are
private: they go to the owner's terminal and the private directory, never into git or
PR text.
"""

from __future__ import annotations

import argparse
import functools
import http.client
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable

from harness.workspace import RUN_ID_RE, ensure_private_layout, new_run_id
from research.eval.baselines import last_n_mean, season_to_date_mean
from research.eval.walkforward import (HOLDOUT_SEASON, HoldoutError, evaluate,
                                       save_error_table)
from research.nfl.sources import (DATASETS, MAX_SEASON, MIN_SEASON, FetchError,
                                  default_opener, fetch, raw_path)
from research.nfl.validate import Table, load_csv, validate

PRIVATE_ENV = "SPORTS_LAB_PRIVATE_DIR"
DEFAULT_POSITIONS = ("QB", "RB", "WR", "TE")
DEFAULT_STATS = ("fantasy_points", "fantasy_points_ppr", "passing_yards", "passing_tds",
                 "rushing_yards", "rushing_tds", "receptions", "receiving_yards",
                 "receiving_tds")
BASELINES = ("season_to_date", "last_n")
DEFAULT_LAST_N = 3
_SEASONS_RE = re.compile(r"^([0-9]{4})(?:-([0-9]{4}))?$")


class UsageError(Exception):
    """A usage or setup error: exit 2."""


def parse_seasons(text: str) -> list[int]:
    """`2023` or `2018-2024` (inclusive, ascending) as a list of seasons."""
    match = _SEASONS_RE.match(text)
    if not match:
        raise UsageError(f"--seasons must be a season or a range like 2018-2024: {text!r}")
    first = int(match.group(1))
    last = int(match.group(2) or first)
    if first > last:
        raise UsageError(f"--seasons range is reversed: {text}")
    if first < MIN_SEASON or last > MAX_SEASON:
        raise UsageError(f"--seasons must be within {MIN_SEASON}..{MAX_SEASON}: {text}")
    return list(range(first, last + 1))


def _private() -> Path:
    configured = os.environ.get(PRIVATE_ENV)
    if not configured:
        raise UsageError(f"{PRIVATE_ENV} must be set")
    return ensure_private_layout(configured)


def _refuse_holdout(seasons: list[int]) -> None:
    if HOLDOUT_SEASON in seasons:
        raise UsageError(f"season {HOLDOUT_SEASON} is the locked holdout; leave it out of "
                         f"--seasons")


def _datasets(names: list[str] | None) -> list[str]:
    """The requested dataset names in registry order (default: all)."""
    wanted = set(names) if names else set(DATASETS)
    return [name for name in DATASETS if name in wanted]


def cmd_ingest(args: argparse.Namespace, opener: Callable[[str, float], Any]) -> int:
    seasons = parse_seasons(args.seasons)
    private = _private()
    for name in _datasets(args.datasets):
        ds = DATASETS[name]
        for season in (seasons if ds.per_season else [None]):
            label = f"{name} {season if season is not None else 'all'}"
            try:
                result = fetch(ds, season, private, opener=opener)
            except (FetchError, OSError, ValueError, http.client.HTTPException) as exc:
                print(f"{label}: FAILED: {exc}", file=sys.stderr)
                return 1
            print(f"{label}: {result.bytes} bytes, sha256 {result.sha256[:12]}, "
                  f"{result.path}")
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    seasons = parse_seasons(args.seasons)
    _refuse_holdout(seasons)
    private = _private()
    failed = 0
    for name in _datasets(args.datasets):
        ds = DATASETS[name]
        files = [(s, raw_path(private, ds, s)) for s in seasons] if ds.per_season \
            else [(None, raw_path(private, ds, None))]
        for file_season, path in files:
            covers = [file_season] if file_season is not None else seasons
            if not os.path.lexists(path):
                for season in covers:
                    print(f"{name} {season}: missing {path} (run ingest)")
                failed += len(covers)
                continue
            try:
                table = load_csv(path, ds)
            except ValueError as exc:
                for season in covers:
                    print(f"{name} {season}: unreadable: {exc}")
                failed += len(covers)
                continue
            for season in covers:
                report = validate(table, ds, season)
                dropped = "".join(f"; dropped {kind} {n}" for kind, n in report.dropped)
                if report.ok:
                    print(f"{name} {season}: ok ({report.rows} rows{dropped})")
                    continue
                failed += 1
                print(f"{name} {season}: {len(report.problems)} problem kind(s), "
                      f"{report.rows} rows{dropped}")
                for problem in report.problems:
                    print(f"  {problem.kind} ({problem.count}): {problem.detail}")
    return 1 if failed else 0


def _load_player_weeks(private: Path, seasons: list[int]) -> Table:
    """One player_week Table for `seasons`, with the columns every file has."""
    ds = DATASETS["player_week"]
    tables = []
    for season in seasons:
        path = raw_path(private, ds, season)
        if not os.path.lexists(path):
            raise UsageError(f"player_week {season} is missing: {path} (run ingest)")
        tables.append(load_csv(path, ds))
    common = set.intersection(*(set(t.columns) for t in tables))
    columns = tuple(c for c in tables[0].columns if c in common)
    rows = tuple(row for t in tables for row in t.rows)
    return Table(dataset=ds.name, columns=columns, rows=rows)


def cmd_baselines(args: argparse.Namespace) -> int:
    seasons = parse_seasons(args.seasons)
    _refuse_holdout(seasons)  # before any file is read
    if args.last_n < 1:
        raise UsageError(f"--last-n must be at least 1: {args.last_n}")
    run_id = args.run_id or new_run_id()
    private = _private()
    predictors = {"season_to_date": ("std", season_to_date_mean),
                  "last_n": (f"last{args.last_n}",
                             functools.partial(last_n_mean, n=args.last_n))}
    chosen = [predictors[b] for b in BASELINES if b in set(args.baselines)]
    directory = private / "evals" / "baselines"
    for suffix, _ in chosen:
        if not RUN_ID_RE.match(f"{run_id}-{suffix}"):
            raise UsageError(f"--run-id must match {RUN_ID_RE.pattern} with its suffix: "
                             f"{run_id}")
        if os.path.lexists(directory / f"{run_id}-{suffix}.csv"):
            raise UsageError(f"a report for run id {run_id} already exists; it is never "
                             f"overwritten")
    table = _load_player_weeks(private, seasons)
    results = [(suffix, evaluate(predictor, table, seasons, args.positions, args.stats))
               for suffix, predictor in chosen]
    print(f"run id: {run_id}")
    for suffix, errors in results:
        path = save_error_table(errors, private, f"{run_id}-{suffix}")
        print(f"\n{suffix}: {path}")
        print(errors.to_csv(), end="")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python3 -m research",
                                     description="Sports Lab M1 data and evaluation.")
    sub = parser.add_subparsers(dest="command", required=True)

    def with_datasets(p: argparse.ArgumentParser) -> None:
        p.add_argument("--seasons", required=True, help="a season or a range like 2018-2024")
        p.add_argument("--datasets", nargs="+", choices=list(DATASETS), default=None,
                       help="datasets (default: all)")

    p = sub.add_parser("ingest", help="download nflverse data (network; owner only)")
    with_datasets(p)
    p = sub.add_parser("validate", help="validate the raw files in the private directory")
    with_datasets(p)
    p = sub.add_parser("baselines", help="score the baselines and save their error tables")
    p.add_argument("--seasons", required=True, help="a season or a range like 2018-2024")
    p.add_argument("--positions", nargs="+", default=list(DEFAULT_POSITIONS))
    p.add_argument("--stats", nargs="+", default=list(DEFAULT_STATS))
    p.add_argument("--baselines", nargs="+", choices=BASELINES, default=list(BASELINES))
    p.add_argument("--last-n", type=int, default=DEFAULT_LAST_N)
    p.add_argument("--run-id", default=None, help="the reports' run id (default: new)")
    return parser


def main(argv: list[str] | None = None, *,
         opener: Callable[[str, float], Any] = default_opener) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "ingest":
            return cmd_ingest(args, opener)
        if args.command == "validate":
            return cmd_validate(args)
        return cmd_baselines(args)
    except (UsageError, HoldoutError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
