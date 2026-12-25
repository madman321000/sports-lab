"""Merging snap counts into the player-week table (M2 module 3, snaps-merge).

The `snaps` dataset identifies players by `pfr_player_id`, while `player_week` uses
`player_id` (the gsis id). `id_map` builds the mapping from `rosters`, and
`merge_snaps` adds the snap columns to the player-week table before `evaluate` is
called, so the evaluator's own cutoff applies to them. Each merged value is that
week's own value. Standard library only.
"""

from __future__ import annotations

from collections import defaultdict

from research.nfl.validate import Table

ROSTER_PFR_COLUMN = "pfr_id"
ROSTER_GSIS_COLUMN = "gsis_id"
SNAPS_PFR_COLUMN = "pfr_player_id"

SNAP_COLUMNS = (
    ("offense_snaps", "snap_offense_snaps"),
    ("offense_pct", "snap_offense_pct"),
)


def _check(table: Table, dataset: str) -> None:
    if not isinstance(table, Table) or table.dataset != dataset:
        raise ValueError(f"expected a {dataset} table")


def _gsis_ids_by_pfr(rosters: Table) -> dict[str, set[str]]:
    _check(rosters, "rosters")
    for column in (ROSTER_PFR_COLUMN, ROSTER_GSIS_COLUMN):
        if column not in rosters.columns:
            raise ValueError(f"the rosters table has no {column} column")
    seen: dict[str, set[str]] = defaultdict(set)
    for row in rosters.rows:
        pfr = row[ROSTER_PFR_COLUMN].strip()
        gsis = row[ROSTER_GSIS_COLUMN].strip()
        if pfr and gsis:
            seen[pfr].add(gsis)
    return seen


def id_map(rosters: Table) -> tuple[dict[str, str], dict[str, int]]:
    """Map each unambiguous pfr id to its gsis id; the counts are `mapped` and `ambiguous`."""
    seen = _gsis_ids_by_pfr(rosters)
    mapping = {pfr: next(iter(ids)) for pfr, ids in seen.items() if len(ids) == 1}
    return mapping, {"mapped": len(mapping), "ambiguous": len(seen) - len(mapping)}


def _key(row, player: str, what: str) -> tuple[int, int, str]:
    try:
        return int(row["season"].strip()), int(row["week"].strip()), player
    except (KeyError, ValueError):
        raise ValueError(f"{what} has no integer season and week") from None


def merge_snaps(player_week: Table, snaps: Table,
                rosters: Table) -> tuple[Table, dict[str, int]]:
    """Return `player_week` plus the snap columns, and counts of dropped snaps rows.

    The counts are `unmatched`, `ambiguous`, and `duplicate` (rows dropped for each reason).
    """
    _check(player_week, "player_week")
    _check(snaps, "snaps")
    added = [target for _, target in SNAP_COLUMNS]
    clash = [name for name in added if name in player_week.columns]
    if clash:
        raise ValueError(f"the player_week table already has columns {clash}")
    for column in (SNAPS_PFR_COLUMN, *(source for source, _ in SNAP_COLUMNS)):
        if column not in snaps.columns:
            raise ValueError(f"the snaps table has no {column} column")

    seen = _gsis_ids_by_pfr(rosters)
    counts = {"unmatched": 0, "ambiguous": 0, "duplicate": 0}
    groups: dict[tuple[int, int, str], list] = defaultdict(list)
    for number, row in enumerate(snaps.rows, start=1):
        ids = seen.get(row[SNAPS_PFR_COLUMN].strip(), set())
        if not ids:
            counts["unmatched"] += 1
        elif len(ids) > 1:
            counts["ambiguous"] += 1
        else:
            player = next(iter(ids))
            groups[_key(row, player, f"snaps record {number}")].append(row)

    by_key = {}
    for key, rows in groups.items():
        if len(rows) > 1:
            counts["duplicate"] += len(rows)
        else:
            by_key[key] = rows[0]

    merged = []
    for number, row in enumerate(player_week.rows, start=1):
        key = _key(row, row["player_id"].strip(), f"player_week record {number}")
        snap = by_key.get(key)
        extra = {target: snap[source] if snap else "" for source, target in SNAP_COLUMNS}
        merged.append({**row, **extra})
    table = Table(dataset=player_week.dataset, columns=(*player_week.columns, *added),
                  rows=tuple(merged), dropped=player_week.dropped)
    return table, counts
