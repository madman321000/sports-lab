"""Tests for research/nfl/snaps.py: mapping snap counts to player ids and merging them.

Every row here is synthetic (made-up players and numbers); no real data is read.
"""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from research.eval.walkforward import evaluate  # noqa: E402
from research.nfl.snaps import (ROSTER_GSIS_COLUMN, ROSTER_PFR_COLUMN,  # noqa: E402
                                SNAP_COLUMNS, id_map, merge_snaps)
from research.nfl.validate import Table  # noqa: E402

PW_COLUMNS = ("player_id", "position", "season", "week", "season_type", "receiving_yards")
SNAP_SOURCE = ("game_id", "season", "week", "pfr_player_id", "offense_snaps", "offense_pct")
ROSTER_COLUMNS = ("season", ROSTER_GSIS_COLUMN, ROSTER_PFR_COLUMN)


def pw_row(player, season, week, yards=10):
    return {"player_id": player, "position": "WR", "season": str(season),
            "week": str(week), "season_type": "REG", "receiving_yards": str(yards)}


def snap_row(pfr, season, week, snaps, pct="0.5"):
    return {"game_id": "g", "season": str(season), "week": str(week),
            "pfr_player_id": pfr, "offense_snaps": str(snaps), "offense_pct": pct}


def roster_row(gsis, pfr, season=2023):
    return {"season": str(season), ROSTER_GSIS_COLUMN: gsis, ROSTER_PFR_COLUMN: pfr}


def player_week(*rows):
    return Table("player_week", PW_COLUMNS, tuple(rows))


def snaps(*rows):
    return Table("snaps", SNAP_SOURCE, tuple(rows))


def rosters(*rows):
    return Table("rosters", ROSTER_COLUMNS, tuple(rows))


ROSTERS = rosters(roster_row("g1", "P1"), roster_row("g2", "P2"))


class IdMapTests(unittest.TestCase):
    def test_id_map_from_rosters(self):
        table = rosters(roster_row("g1", "P1", 2022), roster_row("g1", "P1", 2023),
                        roster_row("g2", "P2"), roster_row("g3", ""), roster_row("", "P4"))
        mapping, counts = id_map(table)
        self.assertEqual(mapping, {"P1": "g1", "P2": "g2"})
        self.assertEqual(counts, {"mapped": 2, "ambiguous": 0})

    def test_ambiguous_pfr_id_left_out(self):
        mapping, counts = id_map(rosters(roster_row("g1", "P1"), roster_row("g9", "P1"),
                                         roster_row("g2", "P2")))
        self.assertEqual(mapping, {"P2": "g2"})
        self.assertEqual(counts, {"mapped": 1, "ambiguous": 1})

    def test_missing_roster_column_is_an_error(self):
        for column in (ROSTER_PFR_COLUMN, ROSTER_GSIS_COLUMN):
            columns = tuple(c for c in ROSTER_COLUMNS if c != column)
            with self.assertRaisesRegex(ValueError, column):
                id_map(Table("rosters", columns, ()))

    def test_wrong_dataset_is_an_error(self):
        with self.assertRaises(ValueError):
            id_map(snaps())


class MergeTests(unittest.TestCase):
    def test_columns_added_in_fixed_order(self):
        pw = player_week(pw_row("g1", 2023, 1))
        merged, counts = merge_snaps(pw, snaps(snap_row("P1", 2023, 1, 40, "0.8")), ROSTERS)
        self.assertEqual(merged.columns, (*PW_COLUMNS, *(t for _, t in SNAP_COLUMNS)))
        self.assertEqual(merged.dataset, "player_week")
        self.assertEqual(merged.rows[0]["snap_offense_snaps"], "40")
        self.assertEqual(merged.rows[0]["snap_offense_pct"], "0.8")
        self.assertEqual(counts, {"unmatched": 0, "ambiguous": 0, "duplicate": 0})

    def test_unmatched_snaps_rows_dropped_and_counted(self):
        pw = player_week(pw_row("g1", 2023, 1))
        merged, counts = merge_snaps(
            pw, snaps(snap_row("P1", 2023, 1, 40), snap_row("ZZ", 2023, 1, 99),
                      snap_row("", 2023, 1, 98)), ROSTERS)
        self.assertEqual(counts["unmatched"], 2)
        self.assertEqual(len(merged.rows), 1)
        self.assertEqual(merged.rows[0]["snap_offense_snaps"], "40")

    def test_ambiguous_mapping_dropped_and_counted(self):
        both = rosters(roster_row("g1", "P1"), roster_row("g9", "P1"))
        pw = player_week(pw_row("g1", 2023, 1), pw_row("g9", 2023, 1))
        merged, counts = merge_snaps(pw, snaps(snap_row("P1", 2023, 1, 40)), both)
        self.assertEqual(counts, {"unmatched": 0, "ambiguous": 1, "duplicate": 0})
        self.assertEqual([r["snap_offense_snaps"] for r in merged.rows], ["", ""])

    def test_merge_keyed_on_season_week_player(self):
        pw = player_week(pw_row("g1", 2023, 7), pw_row("g1", 2023, 8),
                         pw_row("g1", 2024, 7), pw_row("g2", 2023, 7))
        merged, _ = merge_snaps(pw, snaps(snap_row("P1", 2023, "07", 41),
                                          snap_row("P1", 2023, 8, 42),
                                          snap_row("P1", 2022, 7, 43)), ROSTERS)
        self.assertEqual([r["snap_offense_snaps"] for r in merged.rows], ["41", "42", "", ""])
        again, _ = merge_snaps(pw, snaps(snap_row("P1", 2023, 7, 41)), ROSTERS)
        self.assertEqual(again.rows[0]["snap_offense_snaps"], "41")

    def test_missing_snaps_give_missing_values(self):
        pw = player_week(pw_row("g1", 2023, 1), pw_row("g2", 2023, 1))
        merged, _ = merge_snaps(pw, snaps(snap_row("P1", 2023, 1, 0, "0.0")), ROSTERS)
        self.assertEqual(merged.rows[0]["snap_offense_snaps"], "0")
        self.assertEqual(merged.rows[1]["snap_offense_snaps"], "")
        self.assertEqual(merged.rows[1]["snap_offense_pct"], "")

    def test_duplicates_after_mapping_dropped_and_counted(self):
        roster = rosters(roster_row("g1", "P1"), roster_row("g1", "P1b"))
        pw = player_week(pw_row("g1", 2023, 1), pw_row("g1", 2023, 2))
        merged, counts = merge_snaps(
            pw, snaps(snap_row("P1", 2023, 1, 40), snap_row("P1b", 2023, 1, 41),
                      snap_row("P1", 2023, 2, 42)), roster)
        self.assertEqual(counts["duplicate"], 2)
        self.assertEqual([r["snap_offense_snaps"] for r in merged.rows], ["", "42"])

    def test_column_name_collision_is_an_error(self):
        columns = (*PW_COLUMNS, "snap_offense_pct")
        pw = Table("player_week", columns, ())
        with self.assertRaisesRegex(ValueError, "snap_offense_pct"):
            merge_snaps(pw, snaps(), ROSTERS)

    def test_missing_roster_column_is_an_error(self):
        bad = Table("rosters", ("season", ROSTER_GSIS_COLUMN), ())
        with self.assertRaisesRegex(ValueError, ROSTER_PFR_COLUMN):
            merge_snaps(player_week(), snaps(), bad)

    def test_wrong_dataset_is_an_error(self):
        with self.assertRaises(ValueError):
            merge_snaps(snaps(), snaps(), ROSTERS)
        with self.assertRaises(ValueError):
            merge_snaps(player_week(), player_week(), ROSTERS)
        with self.assertRaises(ValueError):
            merge_snaps(player_week(), snaps(), snaps())

    def test_inputs_are_not_mutated_and_order_is_kept(self):
        pw = player_week(pw_row("g2", 2023, 2), pw_row("g1", 2023, 1))
        sn = snaps(snap_row("P1", 2023, 1, 40))
        before = copy.deepcopy((pw, sn, ROSTERS))
        merged, _ = merge_snaps(pw, sn, ROSTERS)
        self.assertEqual((pw, sn, ROSTERS), before)
        self.assertEqual([r["player_id"] for r in merged.rows], ["g2", "g1"])
        for original, new in zip(pw.rows, merged.rows):
            for column in PW_COLUMNS:
                self.assertEqual(original[column], new[column])


class CutoffTests(unittest.TestCase):
    def test_merged_columns_are_cut_off_by_evaluate(self):
        def predictor(history, player, stat):
            values = history.values(player, "snap_offense_snaps")
            return values[-1] if values else None

        pw = player_week(*(pw_row("g1", 2023, week, yards=week * 5) for week in (1, 2, 3, 4)))

        def run(poisoned_week, value):
            rows = [snap_row("P1", 2023, w, value if w == poisoned_week else 10 * w)
                    for w in (1, 2, 3, 4)]
            merged, _ = merge_snaps(pw, snaps(*rows), ROSTERS)
            return evaluate(predictor, merged, [2023], ["WR"], ["receiving_yards"]).to_csv()

        base = run(None, 0)
        self.assertEqual(run(4, 1000000000), base)
        self.assertEqual(run(4, 5000000000), base)
        self.assertNotEqual(run(3, 1000000000), base)


if __name__ == "__main__":
    unittest.main()
