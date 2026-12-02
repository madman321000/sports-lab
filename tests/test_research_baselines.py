"""Tests for research/eval/baselines.py: the season-to-date and last-N mean baselines.

Every row here is synthetic (made-up players and numbers); no real data is read.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from research.eval.baselines import last_n_mean, season_to_date_mean  # noqa: E402
from research.eval.walkforward import History, evaluate  # noqa: E402
from research.nfl.validate import Table  # noqa: E402

COLUMNS = ("player_id", "position", "season", "week", "season_type", "receiving_yards")
POISON = "1000000000"


def row(player: str, season: int, week: int, yards: float | str,
        season_type: str = "REG") -> dict:
    return {"player_id": player, "position": "WR", "season": str(season),
            "week": str(week), "season_type": season_type, "receiving_yards": str(yards)}


ROWS = [row("p1", 2022, 16, 60),
        row("p1", 2022, 17, 70),
        row("p1", 2022, 19, 90, season_type="POST"),
        row("p1", 2023, 1, 10),
        row("p1", 2023, 2, 20),
        row("p1", 2023, 3, 30),
        row("p1", 2023, 4, 40),
        row("p2", 2023, 2, 5),
        row("p1", 2024, 1, 50)]


def history(season: int, week: int, rows: list[dict] = ROWS) -> History:
    return History(rows, season, week)


class SeasonToDateTest(unittest.TestCase):
    def test_season_to_date_mean(self):
        # Only the target season's weeks before the cutoff, not the prior season's.
        self.assertEqual(season_to_date_mean(history(2023, 4), "p1", "receiving_yards"),
                         20.0)
        self.assertEqual(season_to_date_mean(history(2023, 2), "p1", "receiving_yards"),
                         10.0)
        self.assertEqual(season_to_date_mean(history(2023, 5), "p2", "receiving_yards"),
                         5.0)

    def test_season_to_date_mean_returns_float(self):
        value = season_to_date_mean(history(2023, 3), "p1", "receiving_yards")
        self.assertIsInstance(value, float)
        self.assertEqual(value, 15.0)


class LastNTest(unittest.TestCase):
    def test_last_n_mean(self):
        self.assertEqual(last_n_mean(history(2023, 5), "p1", "receiving_yards"), 30.0)
        self.assertEqual(last_n_mean(history(2023, 5), "p1", "receiving_yards", n=1), 40.0)
        self.assertEqual(last_n_mean(history(2023, 5), "p1", "receiving_yards", n=2), 35.0)

    def test_last_n_mean_crosses_seasons_and_uses_fewer_rows_when_short(self):
        # Week 2 of 2023: the last three rows are 2022 week 17, the 2022 playoff
        # game, and 2023 week 1.
        self.assertEqual(last_n_mean(history(2023, 2), "p1", "receiving_yards"),
                         (70 + 90 + 10) / 3)
        # Only one row so far for p2.
        self.assertEqual(last_n_mean(history(2023, 5), "p2", "receiving_yards", n=3), 5.0)
        self.assertEqual(last_n_mean(history(2023, 5), "p1", "receiving_yards", n=100),
                         (60 + 70 + 90 + 10 + 20 + 30 + 40) / 7)

    def test_last_n_refuses_bad_n(self):
        for n in (0, -1, True, 2.0, "3", None):
            with self.subTest(n=n), self.assertRaises((TypeError, ValueError)):
                last_n_mean(history(2023, 5), "p1", "receiving_yards", n=n)


class NoHistoryTest(unittest.TestCase):
    def test_no_history_returns_none(self):
        for baseline in (season_to_date_mean, last_n_mean):
            with self.subTest(baseline=baseline.__name__):
                self.assertIsNone(baseline(history(2022, 1), "p1", "receiving_yards"))
                self.assertIsNone(baseline(history(2023, 5), "nobody", "receiving_yards"))
        # A new season has no season-to-date rows, but last-N still sees last season.
        self.assertIsNone(season_to_date_mean(history(2024, 1), "p1", "receiving_yards"))
        self.assertEqual(last_n_mean(history(2024, 1), "p1", "receiving_yards", n=1), 40.0)
        self.assertIsNone(season_to_date_mean(history(2023, 2), "p2", "receiving_yards"))

    def test_evaluate_counts_none_as_skipped(self):
        table = Table(dataset="player_week", columns=COLUMNS,
                      rows=tuple(r for r in ROWS if r["season"] == "2023"))
        result = evaluate(season_to_date_mean, table, [2023], ["WR"], ["receiving_yards"])
        cell = result.cell("WR", "receiving_yards")
        # Week 1 of p1 and week 2 of p2 have no season-to-date rows.
        self.assertEqual((cell.count, cell.skipped), (3, 2))


class FutureRowsTest(unittest.TestCase):
    def test_baselines_ignore_future_rows(self):
        for season, week in ((2023, 1), (2023, 3), (2023, 5), (2024, 1)):
            poisoned = []
            for r in ROWS:
                r = dict(r)
                if (int(r["season"]), int(r["week"])) >= (season, week):
                    r["receiving_yards"] = POISON
                poisoned.append(r)
            for baseline in (season_to_date_mean, last_n_mean):
                for player in ("p1", "p2"):
                    with self.subTest(season=season, week=week,
                                      baseline=baseline.__name__, player=player):
                        self.assertEqual(
                            baseline(history(season, week, poisoned), player,
                                     "receiving_yards"),
                            baseline(history(season, week), player, "receiving_yards"))

    def test_baselines_through_evaluate_ignore_future_rows(self):
        base = Table(dataset="player_week", columns=COLUMNS, rows=tuple(ROWS))
        for baseline in (season_to_date_mean, last_n_mean):
            predictions: dict = {}

            def recording(h, player, stat, baseline=baseline, out=predictions):
                value = baseline(h, player, stat)
                out[(h.season, h.week, player)] = value
                return value

            evaluate(recording, base, [2023, 2024], ["WR"], ["receiving_yards"])
            for (season, week, player), expected in sorted(predictions.items()):
                poisoned = tuple(
                    {**r, "receiving_yards": POISON}
                    if (int(r["season"]), int(r["week"])) >= (season, week) else r
                    for r in ROWS)
                with self.subTest(baseline=baseline.__name__, season=season, week=week,
                                  player=player):
                    self.assertEqual(baseline(History(poisoned, season, week), player,
                                              "receiving_yards"), expected)


if __name__ == "__main__":
    unittest.main()
